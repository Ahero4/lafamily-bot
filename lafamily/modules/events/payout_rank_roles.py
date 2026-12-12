"""Замена ранговых ролей после ручной отметки ведомости о выплате."""

import asyncio
import re
from collections import Counter
from weakref import WeakValueDictionary

import discord
from aiohttp import ClientError

from lafamily.storage.async_database import database_call
from lafamily.errors import UserError
from lafamily.permissions import require_access_async


_RANK_NAMES = {5: '(5) Боец', 6: '(6) Капитан'}
_SENIOR_RANK = re.compile(r'^\((?:[7-9]|10)\)(?:\s|$)')
_SYNC_BUDGET = 90
_MEMBER_TIMEOUT = 15
_DISCORD_ERRORS = (discord.HTTPException, discord.RateLimited, ClientError, OSError)
_guild_locks = WeakValueDictionary()


def _restoring(interaction):
    backups = getattr(interaction.client, 'backups', None)
    return backups is not None and backups.restoring


async def _require_rank_admin(interaction, store):
    await require_access_async(interaction, store, 'admin')
    guild = interaction.guild
    if guild.id != interaction.guild_id or guild.id != interaction.client.config.guild_id or interaction.user.bot:
        raise UserError('Синхронизация рангов доступна администраторам сервера семьи.')
    if _restoring(interaction):
        raise UserError('База восстанавливается. Повторите действие после запуска бота.')


def _rank_roles(guild):
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        raise UserError('Боту нужно право «Управлять ролями».')
    roles = {}
    for rank, name in _RANK_NAMES.items():
        matches = [role for role in guild.roles if role.name == name]
        if len(matches) != 1:
            raise UserError(f'На сервере должна быть ровно одна роль «{name}».')
        role = matches[0]
        if role.guild.id != guild.id or not role.is_assignable():
            raise UserError(f'Роль «{name}» должна быть обычной и находиться ниже роли бота.')
        permissions = role.permissions
        if permissions.administrator or permissions.manage_roles or permissions.manage_guild:
            raise UserError(f'Роль «{name}» содержит права администратора или управления ролями либо сервером.')
        roles[rank] = role
    return roles


def _bound_rank_roles(guild, role_ids):
    roles = _rank_roles(guild)
    if any(role.id != role_ids[rank] for rank, role in roles.items()):
        raise UserError('Ранговые роли изменились во время обработки.')
    return roles


async def _sync_player(interaction, job, role_ids, reason):
    guild, user_id = interaction.guild, int(job['user_id'])
    try:
        member = await guild.fetch_member(user_id)
    except discord.NotFound as error:
        if error.code == 10007:  # Unknown Member
            return 'skipped'
        raise
    if member.id != user_id or member.guild.id != guild.id:
        raise UserError('Discord вернул другого участника.')
    if member.bot or any(_SENIOR_RANK.match(role.name) for role in member.roles):
        return 'skipped'
    # Сверяем права и актуальные ID после запроса участника, прежде чем менять роли.
    roles = _bound_rank_roles(guild, role_ids)
    rank = job['rank']
    target, opposite = roles[rank], roles[11 - rank]
    current = {role.id for role in member.roles}
    if _restoring(interaction):
        raise UserError('База восстанавливается.')
    if target.id not in current:
        await member.add_roles(target, reason=reason, atomic=True)
    if opposite.id in current:
        if _restoring(interaction):
            raise UserError('База восстанавливается.')
        # После добавления другая роль могла изменить имя, ID или права.
        opposite = _bound_rank_roles(guild, role_ids)[11 - rank]
        await member.remove_roles(opposite, reason=reason, atomic=True)
    return 'applied'


def _retry_message(remaining, details):
    return (f'Осталось обработать ролей: {remaining}. {details} '
            'Чтобы продолжить, снова выберите для этой ведомости статус «Выплачена».')


async def complete_ranked_payout(interaction, store, sheet):
    """Сохраняет статус и обрабатывает очередь ролей в порядке действий по серверу."""
    await _require_rank_admin(interaction, store)
    guild_id, actor_id, number = str(interaction.guild_id), str(interaction.user.id), sheet['id']
    lock = _guild_locks.setdefault(guild_id, asyncio.Lock())
    async with lock:
        await _require_rank_admin(interaction, store)
        updated = await database_call(store, 'transition_payout', guild_id, actor_id, number, 'paid',
                                      revision=sheet['revision'])
        try:
            pending = await database_call(store, 'pending_payout_rank_sync', guild_id, number)
        except UserError:
            if not (_restoring(interaction) or getattr(store, 'paused', False)):
                raise
            return updated, ('Синхронизация ролей отложена на время восстановления базы. '
                             'После запуска снова выберите статус «Выплачена».')
        if not pending:
            return updated, ''
        try:
            role_ids = {rank: role.id for rank, role in _rank_roles(interaction.guild).items()}
        except UserError as error:
            return updated, _retry_message(len(pending), str(error))

        counts = Counter()
        errors = Counter()
        clock = asyncio.get_running_loop().time
        deadline = clock() + _SYNC_BUDGET
        reason = f'Ведомость премий #{number}, администратор {actor_id}'
        for job in pending:
            if _restoring(interaction):
                errors['началось восстановление базы'] += 1
                break
            remaining_time = deadline - clock()
            if remaining_time <= 0:
                errors['истекло время обработки'] += 1
                break
            try:
                async with asyncio.timeout(min(_MEMBER_TIMEOUT, remaining_time)):
                    outcome = await _sync_player(interaction, job, role_ids, reason)
            except TimeoutError:
                errors['Discord не ответил вовремя'] += 1
            except discord.Forbidden:
                errors['Discord отказал в доступе'] += 1
            except _DISCORD_ERRORS:
                errors['Discord не подтвердил изменение'] += 1
            except UserError as error:
                errors[str(error).rstrip('.')] += 1
            else:
                if _restoring(interaction):
                    errors['началось восстановление базы'] += 1
                    break
                try:
                    await database_call(store, 'finish_payout_rank_sync', guild_id, number, job['user_id'], outcome)
                except UserError:
                    if not (_restoring(interaction) or getattr(store, 'paused', False)):
                        raise
                    errors['началось восстановление базы'] += 1
                    break
                counts[outcome] += 1

        summary = f'Роли сверены: {counts["applied"]}. Пропущено: {counts["skipped"]}.'
        remaining = len(pending) - counts.total()
        if remaining:
            details = ', '.join(f'{cause} ({count})' for cause, count in errors.items())
            summary += ' ' + _retry_message(remaining, f'Причина: {details}.')
        return updated, summary
