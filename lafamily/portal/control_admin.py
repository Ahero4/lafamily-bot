"""Настройки, коровник и скупщик. Все записи проходят через штатные методы бота."""
import re

import discord

from lafamily.access_roles import role_ids
from lafamily.portal.control_common import ControlContext, refresh_context, field, form, panel, row
from lafamily.errors import UserError
from lafamily.modules.barn import parse_amount
from lafamily.modules.events.ui import report_embed

DENIED = 'Недостаточно прав для этого действия в Discord.'
CLEANUP = ('Используйте отдельный канал. Бот сохраняет текущий исходник и сводку, '
           'а старые и посторонние сообщения удаляет.')


def _discord_id(value):
    if not re.fullmatch(r'[1-9][0-9]{16,19}', value):
        raise UserError('Укажите Discord ID из 17–20 цифр.')
    return int(value)


async def _channel(ctx, value, *, prices=False):
    try:
        channel = await ctx.guild.fetch_channel(_discord_id(value))
    except (discord.NotFound, discord.Forbidden):
        raise UserError('Канал недоступен. Проверьте ID и доступ бота.') from None
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != ctx.guild_id:
        raise UserError('Нужен текстовый канал на сервере семьи.')
    actor = channel.permissions_for(ctx.member)
    bot = channel.permissions_for(ctx.guild.me)
    if not (actor.view_channel and actor.send_messages and bot.view_channel and bot.send_messages):
        raise UserError('Вам и боту нужен доступ к просмотру и отправке сообщений в канале.')
    if prices:
        if not actor.read_message_history:
            raise UserError('Нужен доступ к истории канала цен.')
        ctx.client.prices.require_channel(channel, ctx.guild)
    elif not bot.embed_links:
        raise UserError('Боту нужно право «Встраивать ссылки» в канале.')
    return channel


def _visible(ctx, channel_id):
    channel = ctx.guild.get_channel(int(channel_id)) if channel_id else None
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != ctx.guild_id:
        return False
    access = channel.permissions_for(ctx.member)
    return access.view_channel and access.read_message_history


async def _settings(ctx, action, params, cmd):
    if ctx.level != 'admin':
        raise UserError(DENIED)
    current = await ctx.db('settings', ctx.guild_id)
    if action == 'read':
        return dict(message='Настройки получены.', expected=current, panel=panel(
            'Роли определяют, кто управляет мероприятиями и выплатами. Укажите ID через запятую.',
            [], [form('configure', 'Сохранить настройки', [
                field('channel', 'ID канала отчётов', value=(current or {}).get('channel_id')),
                field('organizers', 'ID ролей организаторов', value=', '.join(role_ids(current, 'organizer'))),
                field('managers', 'ID ролей руководства', value=', '.join(role_ids(current, 'manager'))),
            ], 'Оба списка ролей будут заменены полностью. В каждом нужно от 1 до 25 ролей.')]))
    if action != 'configure':
        raise UserError(DENIED)
    organizers, managers = (re.split(r'[,\s]+', params[key].strip()) for key in ('organizers', 'managers'))
    existing = {r.id for r in await ctx.guild.fetch_roles() if not r.is_default()}
    if not all(_discord_id(role) in existing for role in organizers + managers):
        raise UserError('Проверьте роли на сервере семьи. Назначать @everyone нельзя.')
    channel = await _channel(ctx, params['channel'])
    ctx = await refresh_context(ctx, cmd)
    await ctx.db('configure', ctx.guild_id, ctx.actor_id, str(channel.id), organizers, managers,
                 expected=cmd.get('expected', current))
    return dict(message='Канал отчётов и роли сохранены в Discord-боте.')


async def _barn_panel(ctx, points, history):
    settings = await ctx.db('settings', ctx.guild_id)
    forms, rows = [], []
    default = (settings or {}).get('channel_id')
    if ctx.level == 'admin':
        forms.append(form('reward', 'Изменить награду', [
            field('points', 'Баллы за один сбор', 'number', value=points)
        ], 'От 0 до 1 000 000 баллов. Изменение действует только на новые сборы.'))
    if points is not None:
        forms.append(form('collect', 'Зарегистрировать сбор', [
            field('member', 'Discord ID участника', value=ctx.actor_id),
            field('amount', 'Сумма в долларах', placeholder='157000 или +157к'),
            field('channel', 'ID канала для карточки сбора', value=default if _visible(ctx, default) else None),
        ], f'Бот опубликует карточку и начислит участнику {points} балл. независимо от суммы.'))
    if ctx.level in ('admin', 'manager'):
        choices = []
        for item in history:
            title = f"№{item['id']} · {item['user_id']} · ${item['amount']}"
            status = 'отменён' if item['cancelled_at'] else f"{item['points']} балл."
            rows.append(row(title, f"{item['occurred_at']} · {status}"))
            if not item['cancelled_at']:
                choices.append((item['id'], title))
        if choices:
            forms.append(form('cancel', 'Отменить сбор', [
                field('report', 'Сбор', 'select', options=choices), field('reason', 'Причина отмены'),
            ], 'Сбор останется в истории, начисление будет исключено из статистики.'))
    summary = ('Администратору нужно задать награду за сбор.' if points is None
               else f'За один сбор начисляется {points} балл. Сумма не влияет на награду.')
    return dict(message='Коровник обновлён.', expected=points, panel=panel(summary, rows, forms))


async def _barn(ctx, action, params, cmd):
    points, history = await ctx.db('control_barn', ctx.guild_id)
    history = [item for item in history if _visible(ctx, item['channel_id'])]
    expected = cmd.get('expected', points)
    if action == 'read':
        return await _barn_panel(ctx, points, history)
    if action == 'reward' and ctx.level == 'admin':
        if not re.fullmatch('[0-9]{1,7}', params['points']):
            raise UserError('Укажите целое число баллов от 0 до 1 000 000.')
        ctx = await refresh_context(ctx, cmd)
        await ctx.db('configure_barn', ctx.guild_id, ctx.actor_id, int(params['points']), expected=expected)
        return dict(message='Награда за новые сборы сохранена.')
    if action == 'cancel' and ctx.level in ('admin', 'manager'):
        item = next((r for r in history if str(r['id']) == params['report'] and not r['cancelled_at']), None)
        if not item:
            raise UserError('Сбор недоступен. Обновите список.')
        report = await ctx.db('report', ctx.guild_id, item['id'])
        ctx = await refresh_context(ctx, cmd)
        if not _visible(ctx, report['channel_id']):
            raise UserError(DENIED)
        saved = await ctx.db('cancel_report', ctx.guild_id, ctx.actor_id, item['id'], params['reason'],
                             expected=report)
        try:
            updated = await ctx.client.events.update_report_card(ctx.guild, saved)
        except (discord.HTTPException, OSError, UserError):
            updated = False
        return dict(message='Сбор отменён.' if updated else 'Сбор отменён. Проверьте карточку в Discord.')
    if action != 'collect':
        raise UserError(DENIED)
    amount = parse_amount(params['amount'])
    channel = await _channel(ctx, params['channel'])
    try:
        member = await ctx.guild.fetch_member(_discord_id(params['member']))
    except (discord.NotFound, discord.Forbidden):
        raise UserError('Участник недоступен на сервере семьи.') from None
    if member.bot or str(member.id) != params['member']:
        raise UserError('Укажите участника семьи. Ботам баллы не начисляются.')
    ctx = await refresh_context(ctx, cmd)
    permissions = channel.permissions_for(ctx.member)
    if not permissions.view_channel or not permissions.send_messages:
        raise UserError(DENIED)
    report = await ctx.db('create_barn_collection', ctx.guild_id, ctx.actor_id, str(member.id),
                          str(channel.id), "barn:" + cmd['id'], amount, expected=expected)
    saved = f"Сбор №{report['id']} сохранён."
    if report['message_id'] or report['cancelled_at']:
        return dict(message=saved)
    try:
        mentions = discord.AllowedMentions.none()
        message = await channel.send(embed=report_embed(report), allowed_mentions=mentions)
        await ctx.db('attach_message', ctx.guild_id, report['id'], str(message.id))
        latest = await ctx.db('report', ctx.guild_id, report['id'])
        if latest['cancelled_at']:
            await message.edit(embed=report_embed(latest), allowed_mentions=mentions)
    except (discord.HTTPException, OSError, UserError):
        return dict(message=saved + ' Публикация карточки не подтверждена. Не повторяйте сбор.')
    return dict(message=saved)


async def _prices(ctx, action, params, cmd):
    if ctx.level not in ('manager', 'admin'):
        raise UserError(DENIED)
    service = ctx.client.prices
    service.require_enabled()
    settings = await ctx.db('price_settings', ctx.guild_id)
    current = (settings or {}).get('channel_id')
    if current and not _visible(ctx, current) and ctx.level != 'admin':
        raise UserError(DENIED)
    if action == 'read':
        forms = [form('configure', 'Настроить канал цен', [
            field('channel', 'ID отдельного канала цен', value=current if _visible(ctx, current) else None)
        ], CLEANUP)]
        rows = []
        if current:
            try:
                await _channel(ctx, current, prices=True)
            except UserError:
                rows.append(row('Канал недоступен', 'Проверьте настройки и права.'))
            else:
                last = await ctx.db('latest_price_publication', ctx.guild_id, current)
                if last:
                    rows.append(row('Последний исходный отчёт', last['source_id']))
                forms.append(form('process', 'Сравнить цены', [
                    field('message', 'ID сообщения с отчётом'),
                ], 'Бот опубликует или обновит сравнение без личных уведомлений. ' + CLEANUP))
        return dict(message='Настройки цен получены.', expected=settings, panel=panel(CLEANUP, rows, forms))
    if action == 'configure':
        channel = await _channel(ctx, params['channel'], prices=True)
        ctx = await refresh_context(ctx, cmd)
        if not _visible(ctx, str(channel.id)) or not channel.permissions_for(ctx.member).send_messages:
            raise UserError(DENIED)
        await ctx.db('configure_prices', ctx.guild_id, ctx.actor_id, str(channel.id),
                     expected=cmd.get('expected', settings))
        return dict(message='Канал цен сохранён. ' + CLEANUP)
    if action != 'process' or not current:
        raise UserError(DENIED)
    channel = await _channel(ctx, current, prices=True)
    try:
        source = await channel.fetch_message(_discord_id(params['message']))
    except (discord.NotFound, discord.Forbidden):
        raise UserError('Сообщение недоступно в канале цен.') from None
    async def check_access():
        fresh = await refresh_context(ctx, cmd)
        if (not _visible(fresh, current) or not channel.permissions_for(fresh.member).send_messages
                or await fresh.db('price_settings', fresh.guild_id) != cmd.get('expected', settings)):
            raise UserError('Настройки или доступ изменились. Обновите раздел.')

    status = await service.process(source, notify=False, before_effect=check_access)
    if status == 'unrecognized':
        raise UserError('Не удалось распознать полный отчёт трёх скупщиков и раздел продуктов.')
    if status == 'ignored':
        raise UserError('Сообщение не подходит для обработки.')
    return dict(message={
        'published': 'Сравнение опубликовано.',
        'updated': 'Сравнение обновлено.',
        'already_done': 'Сообщение уже обработано.',
    }[status])


async def dispatch(ctx: ControlContext, cmd):
    if ctx.level not in ('admin', 'manager', 'organizer'):
        raise UserError(DENIED)
    section, action, params = cmd['section'], cmd['action'], cmd['params']
    if section == 'settings':
        return await _settings(ctx, action, params, cmd)
    if section == 'barn':
        return await _barn(ctx, action, params, cmd)
    if section == 'prices':
        return await _prices(ctx, action, params, cmd)
    if section == 'roles':
        from lafamily.portal.control_roles import dispatch as execute
    elif section == 'announcements':
        from lafamily.portal.control_announcements import dispatch as execute
    else:
        raise UserError(DENIED)
    return await execute(ctx, cmd)
