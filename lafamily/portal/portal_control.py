"""Последовательный обмен командами управления независимо от очереди самозаписи."""
import asyncio
import logging
import re
from types import SimpleNamespace
from uuid import UUID

import aiohttp
import discord

from lafamily.storage.async_database import database_call
from lafamily.portal.control_common import ACTION, FIELD, ControlContext, digest, text_limit
from lafamily.errors import UncertainResult, UserError
from lafamily.permissions import check_access
from lafamily.storage.portal_store import check_command_deadline

logger = logging.getLogger(__name__)
SECTIONS = {'reports', 'payouts', 'roles', 'announcements', 'barn', 'prices', 'settings'}
COMMAND_FIELDS = {'id', 'actorDiscordId', 'section', 'action', 'params', 'revision', 'expiresAt'}
SNOWFLAKE = re.compile(r'[1-9][0-9]{16,19}')
STALE = 'Данные или права изменились. Обновите раздел.'


async def dispatch(ctx, cmd):
    if cmd['section'] in ('reports', 'payouts'):
        from lafamily.portal.control_events import dispatch as execute
    else:
        from lafamily.portal.control_admin import dispatch as execute
    return await execute(ctx, cmd)


def _uuid(key):
    try:
        return isinstance(key, str) and str(UUID(key)) == key.lower()
    except ValueError:
        return False


def _validate_response(data, sent):
    if (not isinstance(data, dict) or set(data) != {'version', 'ack', 'commands'}
            or type(data['version']) is not int or data['version'] != 1):
        raise ValueError('Некорректный ответ портала.')
    ack, commands = data['ack'], data['commands']
    if (not isinstance(ack, list) or len(ack) > len(sent) or not all(_uuid(key) for key in ack)
            or len(set(ack)) != len(ack) or not set(ack) <= {result['id'] for result in sent}
            or not isinstance(commands, list) or len(commands) > 3
            or not all(isinstance(cmd, dict) and _uuid(cmd.get('id')) for cmd in commands)
            or len({cmd['id'] for cmd in commands}) != len(commands)):
        raise ValueError('Некорректная очередь управления.')


def _validate_command(cmd):
    params, revision, action = cmd.get('params'), cmd.get('revision'), cmd.get('action')
    if (set(cmd) != COMMAND_FIELDS or not isinstance(cmd['actorDiscordId'], str)
            or not SNOWFLAKE.fullmatch(cmd['actorDiscordId'])
            or not isinstance(cmd['section'], str) or cmd['section'] not in SECTIONS
            or not isinstance(action, str) or not ACTION.fullmatch(action)
            or not isinstance(revision, str) or text_limit(revision, 128) != revision
            or not isinstance(params, dict) or len(params) > 24
            or any(not FIELD.fullmatch(k) or not isinstance(v, str) or text_limit(v, 2000) != v
                   for k, v in params.items())
            or (action == 'read' and (params or revision)) or (action != 'read' and not revision)):
        raise UserError('Некорректный запрос управления.')
    check_command_deadline(cmd)


def _validate_form(cmd, panel):
    if panel['revision'] != cmd['revision']:
        raise UserError(STALE)
    form = next((f for f in panel['forms'] if f['action'] == cmd['action']), None)
    if not form:
        raise UserError('Действие недоступно. Обновите раздел.')
    fields = {f['name']: f for f in form['fields']}
    if cmd['params'].keys() - fields.keys():
        raise UserError('В запросе есть неизвестные поля.')
    for name, field in fields.items():
        value = cmd['params'].get(name, '')
        if field.get('required', True) and not value.strip():
            raise UserError('Заполните обязательные поля.')
        if value and ('options' in field or field['type'] == 'select'):
            if value not in {option['value'] for option in field.get('options', [])}:
                raise UserError('Недоступный вариант. Обновите раздел.')


class PortalControl:
    def __init__(self, client, origin, token):
        self.client = client
        self.guild_id = str(client.config.guild_id)
        self.url = origin + '/api/integrations/family-bot/control'
        self.headers = {'Origin': origin, 'Authorization': 'Bearer ' + token}

    def ready(self):
        return self.client.is_ready() and not self.client.backups.restoring

    async def db(self, method, *args):
        return await database_call(self.client.store, method, self.guild_id, *args)

    async def context(self, actor):
        guild = self.client.get_guild(int(self.guild_id))
        if guild is None or str(guild.id) != self.guild_id:
            raise UserError('Сервер семьи недоступен.')
        try:
            member = await guild.fetch_member(int(actor))
        except (discord.NotFound, discord.Forbidden):
            raise UserError('Участник недоступен в Discord.') from None
        if member.bot or str(member.id) != actor or str(member.guild.id) != self.guild_id:
            raise UserError('Нет доступа к управлению семьёй.')
        access = SimpleNamespace(guild=guild, user=member, permissions=member.guild_permissions)
        level = 'admin'
        if not access.permissions.administrator:
            settings = await self.db('settings')
            try:
                check_access(access, settings, 'manager')
                level = 'manager'
            except UserError:
                check_access(access, settings, 'organizer')
                level = 'organizer'
        return ControlContext(self.client, guild, member, level, self.guild_id, actor)

    async def command(self, cmd):
        key, fingerprint = cmd['id'], digest(cmd)
        actor = cmd.get('actorDiscordId')
        actor = actor if isinstance(actor, str) and SNOWFLAKE.fullmatch(actor) else None
        if not await self.db('portal_control_claim', key, fingerprint, actor):
            return
        ctx = None
        try:
            _validate_command(cmd)
            ctx = await self.context(cmd['actorDiscordId'])
            if not self.ready():
                return
            check_command_deadline(cmd)
            if cmd['action'] != 'read':
                # Не доверяем форме из вкладки, открытой до изменения состава или прав.
                current = await dispatch(ctx, dict(cmd, action='read', revision='', params={}))
                _validate_form(cmd, current['panel'])
                # Снимок сформирован локально. Его нельзя подменить полем запроса.
                if 'expected' in current:
                    cmd = dict(cmd, expected=current['expected'])
                if not self.ready():
                    return
                previous = ctx
                ctx = await self.context(cmd['actorDiscordId'])
                if ctx.level != previous.level:
                    raise UserError(STALE)
                if not self.ready():
                    return
                check_command_deadline(cmd)
            reply = await dispatch(ctx, cmd)
            result = dict(id=key, status='success', message=text_limit(reply['message'], 500) or 'Готово.')
            if cmd['action'] == 'read':
                # Не храним в журнале данные, доступ к которым могли отозвать до отправки.
                result['read'] = dict(section=cmd['section'], expiresAt=cmd['expiresAt'],
                                      revision=reply['panel']['revision'])
        except UncertainResult as error:
            result = dict(id=key, status='uncertain', message=text_limit(error, 500))
        except UserError as error:
            result = dict(id=key, status='failed', message=text_limit(error, 500) or 'Запрос отклонён.')
        except Exception as error:
            logger.warning('Ошибка управления через портал (%s)', type(error).__name__)
            result = dict(id=key, status='uncertain', message='Проверьте результат на сервере Discord.')
        if self.ready():
            scope = (ctx.actor_id, ctx.level) if 'read' in result else ()
            await self.db('portal_control_finish', key, fingerprint, result, *scope)

    async def results(self):
        results = []
        for actor, level, result in await self.db('portal_control_batch'):
            scope = result.pop('read', None)
            if scope:
                read = dict(id=result['id'], section=scope['section'], actorDiscordId=actor,
                            expiresAt=scope['expiresAt'], action='read', revision='', params={})
                try:
                    check_command_deadline(read)
                    ctx = await self.context(actor)
                    if ctx.level != level or not self.ready():
                        raise UserError(STALE)
                    current = await dispatch(ctx, read)
                    check_command_deadline(read)
                    if current['panel']['revision'] != scope['revision']:
                        raise UserError(STALE)
                    result['panel'] = current['panel']
                except UserError:
                    result = dict(id=result['id'], status='failed', message=STALE)
            results.append(result)
        return results

    async def exchange(self, session):
        if not self.ready():
            return 1
        results = await self.results()
        if not self.ready():
            return 1
        batch = dict(version=1, guildId=self.guild_id, results=results)
        async with session.post(self.url, headers=self.headers, json=batch, allow_redirects=False) as response:
            if response.status in (404, 405):
                return 60
            if response.status != 200:
                raise RuntimeError('Портал временно недоступен.')
            data = await response.json()
        _validate_response(data, results)
        if self.ready() and data['ack']:
            await self.db('portal_control_ack', data['ack'])
        for cmd in data['commands']:
            if not self.ready():
                break
            await self.command(cmd)
        return 0.1 if data['commands'] or data['ack'] else 1

    async def run(self):
        delay = 1
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            while True:
                try:
                    delay = await self.exchange(session)
                except Exception as error:
                    # Исключения транспорта могут содержать адрес, заголовки или данные участника.
                    logger.warning('Обмен управления с порталом отложен (%s)', type(error).__name__)
                    delay = min(max(delay * 2, 1), 60)
                await asyncio.sleep(delay)
