"""Заявки из каналов проверки, доступных участнику в Discord."""
import re

import discord

from lafamily.portal.control_common import digest, field, form, panel, refresh_context, row
from lafamily.errors import UserError
from lafamily.modules.onboarding import validate_identity

DECISIONS = {0: 'Ожидает проверки', 1: 'Утверждена', -1: 'Отклонена'}
DELIVERY = {'sent': 'ЛС доставлено', 'failed': 'ЛС не доставлено', 'pending': 'ожидает отправки',
            'legacy': 'прежнее решение'}


def _visible(ctx, channel):
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != ctx.guild_id:
        return False
    permissions = channel.permissions_for(ctx.member)
    return permissions.view_channel and permissions.read_message_history


def _selection(requests):
    return field('message', 'Заявка', 'select', options=[
        (r['message_id'], f"{r['name']} | {r['static']} · {r['user_id']} · №{r['message_id']}")
        for r in requests])


async def _reviews(ctx):
    channels = {str(c.id): c for c in ctx.guild.text_channels if _visible(ctx, c)}
    requests = await ctx.db('onboarding_reviews', ctx.guild_id, list(channels))
    rows, pending, decided, forms = [], [], [], []
    for request in requests:
        decision = request['approved']
        channel = channels[request['review_channel_id']]
        detail = f"{DECISIONS[decision]} · Discord ID {request['user_id']} · #{channel.name} · №{request['message_id']}"
        if decision:
            detail += ' · ' + DELIVERY.get(request['notification_state'], 'доставка не подтверждена')
            if request['reason']:
                detail += '\n' + request['reason']
            decided.append(request)
        else:
            pending.append(request)
        rows.append(row(f"{request['name']} | {request['static']}", detail))

    if pending:
        forms.append(form('approve', 'Утвердить заявку', [
            _selection(pending), field('name', 'Исправленное имя и фамилия', required=False),
            field('static', 'Исправленный Static ID', required=False)],
            'Оставьте поля исправлений пустыми, чтобы сохранить данные заявки. Бот изменит ник и выдаст роль.'))
        forms.append(form('reject', 'Отклонить заявку', [
            _selection(pending), field('reason', 'Причина отказа (до 500 символов)', 'textarea')]))
    if decided:
        forms.append(form('repair', 'Обновить карточку и доставку', [_selection(decided)],
                          'Решение не меняется. Бот отправит ЛС, только если ещё не отправлял его или Discord отклонил доставку.'))
    summary = 'До 100 заявок из доступных каналов проверки. В начале списка ожидающие решения.'
    settings = None
    if ctx.level in ('admin', 'manager'):
        settings = await ctx.db('onboarding_settings', ctx.guild_id)
        visible = settings if settings and {settings['entry_id'], settings['review_id']} <= channels.keys() else {}
        forms.append(form('configure', 'Настроить получение роли', [
            field('entry', 'ID канала формы', value=visible.get('entry_id')),
            field('review', 'ID канала проверки', value=visible.get('review_id')),
            field('role', 'ID выдаваемой роли', value=visible.get('role_id'))],
            'Бот опубликует форму в указанном канале. Прежние заявки сохранят назначенную им роль.'))
    result = panel(summary, rows, forms)
    result['revision'] = digest([result['revision'], requests, settings])
    return result, requests


def _grantable(ctx, role):
    if role is None or str(role.guild.id) != ctx.guild_id:
        raise UserError('Выберите роль этого сервера.')
    if ctx.level != 'admin':
        if role >= ctx.member.top_role:
            raise UserError('Выдаваемая роль должна быть ниже вашей высшей роли Discord.')
        if not role.permissions.is_subset(ctx.member.guild_permissions):
            raise UserError('Выдаваемая роль содержит права сервера, которых у вас нет.')


async def _configure(ctx, cmd):
    if ctx.level not in ('manager', 'admin'):
        raise UserError('Настроить получение роли может только руководство или администратор.')
    p = cmd['params']
    if any(not re.fullmatch(r'[1-9][0-9]{16,19}', p.get(key, '')) for key in ('entry', 'review', 'role')):
        raise UserError('Укажите ID каналов и роли Discord.')
    channels = []
    for key in ('entry', 'review'):
        try:
            channel = await ctx.guild.fetch_channel(int(p[key]))
        except (discord.NotFound, discord.Forbidden):
            raise UserError('Канал формы или проверки недоступен.') from None
        if not _visible(ctx, channel) or str(channel.id) != p[key]:
            raise UserError('Проверьте доступ к каналам формы и проверки.')
        if not channel.permissions_for(ctx.member).send_messages:
            raise UserError('Чтобы настроить форму, вам нужно право отправки сообщений в обоих каналах.')
        if key == 'review' and not channel.permissions_for(ctx.guild.me).read_message_history:
            raise UserError('Боту нужно читать историю сообщений в канале проверки.')
        channels.append(channel)
    role = ctx.guild.get_role(int(p['role']))
    _grantable(ctx, role)

    async def before_effect():
        fresh = await refresh_context(ctx, cmd)
        current_role = fresh.guild.get_role(role.id)
        _grantable(fresh, current_role)
        fresh.client.onboarding.check_role(fresh.guild, current_role)
        for channel in channels:
            current = fresh.guild.get_channel(channel.id)
            if not _visible(fresh, current) or not current.permissions_for(fresh.member).send_messages:
                raise UserError('Нет доступа к каналам формы или проверки.')

    await ctx.client.onboarding.configure(ctx.guild_id, ctx.guild, *channels, role, before_effect=before_effect)
    return dict(message='Форма опубликована. Настройки получения роли сохранены.')


async def _card(ctx, request):
    try:
        channel = await ctx.guild.fetch_channel(int(request['review_channel_id']))
        if not _visible(ctx, channel) or str(channel.id) != request['review_channel_id']:
            raise UserError('Нет доступа к каналу проверки.')
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.read_message_history and permissions.embed_links):
            raise UserError('Бот не может прочитать и обновить карточку заявки.')
        message = await channel.fetch_message(int(request['message_id']))
    except (discord.NotFound, discord.Forbidden):
        raise UserError('Карточка заявки недоступна.') from None
    if (str(message.id) != request['message_id'] or message.channel.id != channel.id
            or message.author.id != ctx.client.user.id):
        raise UserError('Карточка заявки не найдена.')
    return message


async def dispatch(ctx, cmd) -> dict:
    if ctx.level not in ('organizer', 'manager', 'admin'):
        raise UserError('Недостаточно прав для проверки заявок.')
    service = ctx.client.onboarding
    action, params = cmd['action'], cmd['params']
    async with service.lock:
        ctx = await refresh_context(ctx, cmd)
        current, requests = await _reviews(ctx)
        if action == 'read':
            return dict(message='Заявки загружены.', panel=current)
        if cmd['revision'] != current['revision']:
            raise UserError('Заявки или права изменились. Обновите раздел.')
        if action == 'configure':
            return await _configure(ctx, cmd)
        request = next((r for r in requests if r['message_id'] == params.get('message')), None)
        if not request or action not in ('approve', 'reject', 'repair'):
            raise UserError('Заявка или действие недоступны.')
        if bool(request['approved']) != (action == 'repair'):
            raise UserError('Состояние заявки изменилось. Обновите раздел.')
        message = await _card(ctx, request)

        async def before_effect():
            fresh = await refresh_context(ctx, cmd)
            if action == 'approve':
                role = fresh.guild.get_role(int(request['role_id']))
                _grantable(fresh, role)
                service.check_role(fresh.guild, role)
            if not _visible(fresh, fresh.guild.get_channel(message.channel.id)):
                raise UserError('Нет доступа к каналу проверки.')

        args = (ctx.guild_id, ctx.guild, ctx.member, message)
        if action == 'repair':
            result = await service.deliver(*args, before_effect=before_effect)
        else:
            approval = None
            if action == 'approve':
                approval = validate_identity(params.get('name', '').strip() or request['name'],
                                             params.get('static', '').strip() or request['static'])
            result = await service.decide(*args, approval=approval, reason=params.get('reason', '').strip(),
                                          before_effect=before_effect)
        return dict(message=result)
