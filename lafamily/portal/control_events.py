"""Управление отчётами МП и премиями с проверкой прав и публикацией в Discord."""
import asyncio
import re
from types import SimpleNamespace

import discord

from lafamily.portal.control_common import digest, field, form, panel, refresh_context, row
from lafamily.errors import UserError
from lafamily.modules.events.models import DIRECT_REPORT_REQUEST_PREFIX, Draft
from lafamily.modules.events.payout_calculation import ranked_payout_preview
from lafamily.modules.events.payout_notices import send_ranked_notice
from lafamily.modules.events.payout_rank_roles import complete_ranked_payout
from lafamily.modules.events.ranked_payouts import (
    STATES, cancel_payout_draft, post_ranked_draft, post_ranked_sheet, refresh_payout_draft,
)
from lafamily.modules.events.service import publish_report_message
from lafamily.modules.events.time import display_date, parse_event_date, week_range
from lafamily.permissions import check_access
from lafamily.storage.portal_store import check_command_deadline


def _number(value, *, optional=False):
    if optional and not value:
        return None
    if not value or not re.fullmatch(r'[0-9]{1,19}', value) or int(value) > 2**63 - 1:
        raise UserError('Укажите целое неотрицательное число.')
    return int(value)


def _discord_id(value):
    if not value or not re.fullmatch(r'[1-9][0-9]{16,19}', value):
        raise UserError('Укажите корректный Discord ID.')
    return value


def _players(value):
    if not value:
        return []
    players = list(dict.fromkeys(_discord_id(item) for item in re.split(r'[\s,]+', value.strip())))
    if len(players) > 100:
        raise UserError('В отчёте может быть не более 100 участников.')
    return players


async def _member(ctx, key):
    try:
        member = await ctx.guild.fetch_member(int(key))
    except discord.DiscordException:
        raise UserError('Участник недоступен на сервере семьи.') from None
    if member.bot or str(member.id) != key or str(member.guild.id) != ctx.guild_id:
        raise UserError('Проверьте состав. Указывайте только участников сервера семьи.')
    return member


def _require_channel_access(channel, member, *, post):
    rights = channel.permissions_for(member)
    if not rights.view_channel or not rights.read_message_history or (post and not rights.send_messages):
        raise UserError('Нет доступа к каналу в Discord.')


async def _access(ctx, cmd, level, *, refresh=False, channel=None, post=True):
    if refresh:
        ctx = await refresh_context(ctx, cmd)
    member = ctx.member
    if (str(ctx.guild.id) != ctx.guild_id or str(ctx.client.config.guild_id) != ctx.guild_id
            or str(member.guild.id) != ctx.guild_id or str(member.id) != ctx.actor_id
            or member.bot or cmd['actorDiscordId'] != ctx.actor_id):
        raise UserError('Действие доступно только на сервере семьи.')
    settings = await ctx.db('settings', ctx.guild_id) if level != 'admin' else None
    actor = SimpleNamespace(guild=ctx.guild, user=member, guild_id=ctx.guild.id, client=ctx.client,
                            permissions=member.guild_permissions)
    check_access(actor, settings, level)
    if channel:
        _require_channel_access(channel, member, post=post)
    if ctx.client.backups.restoring or not ctx.client.is_ready():
        raise UserError('Бот переподключается. Обновите раздел.')
    check_command_deadline(cmd)
    return actor


async def _channel(ctx, key, *, post=False):
    try:
        channel = await ctx.guild.fetch_channel(int(_discord_id(key)))
    except discord.DiscordException:
        raise UserError('Канал недоступен. Проверьте настройки Discord.') from None
    if (not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != ctx.guild_id
            or str(channel.id) != key):
        raise UserError('Выберите текстовый канал сервера семьи.')
    _require_channel_access(channel, ctx.member, post=post)
    if post:
        bot = channel.permissions_for(ctx.guild.me) if ctx.guild.me else None
        if not (bot and bot.view_channel and bot.read_message_history and bot.embed_links and bot.send_messages):
            raise UserError('Боту нужны чтение истории, отправка сообщений и вставка ссылок.')
        await ctx.db('ensure_channel_separation', ctx.guild_id, key)
    return channel


def _check_revision(cmd, data):
    if data['revision'] != cmd['revision']:
        raise UserError('Данные изменились. Обновите раздел.')


def _report_forms(level, kinds, reports, channel):
    forms = [form('set_type', 'Добавить вид МП или изменить ставки', [
        field('name', 'Название вида МП'),
        field('points', 'Базовые баллы', 'number', required=False),
        field('win', 'Бонус за победу', 'number', required=False),
        field('mvp', 'Бонус MVP', 'number', required=False),
    ], 'Для нового вида укажите базовые баллы. Пустое поле сохраняет ставку, 0 отключает бонус.')]
    options = [(kind['id'], kind['name']) for kind in kinds]
    date = field('date', 'Дата и время по Москве', required=False, placeholder='ГГГГ-ММ-ДД ЧЧ:ММ')
    note = field('note', 'Примечание', required=False)
    mvp = field('mvp', 'Discord ID участника MVP', required=False)
    outcomes = [('win', 'Победа'), ('no_win', 'Без победы')]
    if kinds:
        kind = field('kind', 'Вид МП', 'select', options=options)
        if channel:
            forms.append(form('create_report', 'Сохранить отчёт и начислить баллы', [
                kind, date, note, field('members', 'Discord ID участников через пробел или запятую', 'textarea'),
                field('outcome', 'Итог, если включён для этого вида', 'select', options=outcomes, required=False),
                mvp, field('duplicates', 'Номера проверенных похожих отчётов через запятую', required=False),
            ], 'Бот опубликует отчёт в канале МП. Без даты используется текущее время. '
               'Похожие отчёты разрешайте только после проверки.'))
        if level in ('admin', 'manager'):
            forms.append(form('disable_type', 'Отключить вид МП', [kind], 'Сохранённые отчёты останутся в истории.'))
    active = [(r['id'], f"#{r['id']} · {r['type_name']} · {display_date(r['occurred_at'])}")
              for r in reports if not r['cancelled_at']]
    if active and level in ('admin', 'manager'):
        number = field('number', 'Отчёт', 'select', options=active)
        if level == 'admin':
            changes = [number, date, note,
                       field('clearNote', 'Убрать примечание', 'select', options=[('yes', 'Да')], required=False),
                       field('add', 'Добавить участника по Discord ID', required=False),
                       field('remove', 'Убрать участников по Discord ID', 'textarea', required=False),
                       field('outcome', 'Итог', 'select', options=outcomes + [('none', 'Без итога')], required=False),
                       mvp, field('clearMvp', 'Снять MVP', 'select', options=[('yes', 'Да')], required=False),
                       field('points', 'Базовые баллы', 'number', required=False),
                       field('winBonus', 'Бонус за победу', 'number', required=False),
                       field('mvpBonus', 'Бонус MVP', 'number', required=False)]
            if kinds:
                changes.insert(1, dict(kind, required=False))
            forms.append(form('edit_report', 'Исправить отчёт', changes,
                              'Пустые поля сохраняют значения. Баллы будут пересчитаны.'))
        forms.append(form('cancel_report', 'Отменить отчёт', [number, field('reason', 'Причина')],
                          'Начисленные по этому отчёту баллы будут исключены.'))
    return forms


async def _reports(ctx):
    guild = ctx.guild_id
    settings = await ctx.db('settings', guild)
    channel = settings['channel_id'] if settings else None
    reports = []
    target = await _channel(ctx, channel) if channel else None
    if target:
        reports = await ctx.db('portal_control_reports', guild, channel)
    kinds = await ctx.db('types', guild)
    rows = []
    for report in reports:
        detail = f"{display_date(report['occurred_at'])} МСК · {report['points']} балл. каждому"
        if report['outcome']:
            detail += ' · победа' if report['outcome'] == 'win' else ' · без победы'
        if report['mvp_id']:
            detail += f" · MVP {report['mvp_id']} +{report['mvp_bonus']}"
        if report['cancelled_at']:
            detail += f" · отменён ({report['cancel_reason']})"
        detail += f"\n{report['note']}\nСостав ({len(report['members'])}) · " + ', '.join(report['members'])
        rows.append(row(f"#{report['id']} · {report['type_name']}", detail))
    if ctx.level == 'admin':
        for item in await ctx.db('points_summary', guild, week_range()):
            rows.append(row(f"Баллы · {item['user_id']}",
                            f"Всего {item['total_points']} · текущая неделя {item['week_points']}"))
    for kind in kinds:
        rows.append(row(kind['name'], f"{kind['points']} балл. · победа +{kind['win_bonus']} · MVP +{kind['mvp_bonus']}"))
    summary = (f'Канал МП {channel}. Последние 20 отчётов.' if channel else 'Настройте канал МП в Discord.')
    if ctx.level == 'admin':
        summary += ' В сводке баллов первые 20 участников по общему результату.'
    data = panel(summary, rows, _report_forms(ctx.level, kinds, reports, channel))
    # Полный состав и ставки участвуют в проверке даже при сокращении текста на экране.
    config = dict(settings=settings, kinds=kinds)
    data['revision'] = digest([data['revision'], reports, config])
    return data, target, {str(r['id']): r for r in reports}, config


def _kind(config, params):
    for kind in config['kinds']:
        if str(kind['id']) == params.get('kind'):
            return kind
    raise UserError('Выберите активный вид МП.')


async def _create_report(ctx, cmd, channel, config):
    params = cmd['params']
    kind = _kind(config, params)
    outcome = params.get('outcome', '')
    if (kind['win_enabled'] and outcome not in ('win', 'no_win')) or (not kind['win_enabled'] and outcome):
        raise UserError('Укажите итог только для вида МП с включённым результатом.')
    members = _players(params.get('members'))
    note = params.get('note', '').strip()
    if not members or len(note) > 300:
        raise UserError('Укажите состав и примечание длиной до 300 символов.')
    mvp = params.get('mvp') or None
    draft = Draft(
        guild_id=ctx.guild_id, organizer_id=ctx.actor_id, channel_id=str(channel.id),
        type_id=kind['id'], type_name=kind['name'], points=kind['points'],
        occurred_at=parse_event_date(params.get('date')), note=note, members=members,
        request_id=DIRECT_REPORT_REQUEST_PREFIX + 'portal:' + cmd['id'], enforce_duplicates=True,
        outcome=outcome, win_bonus=kind['win_bonus'] if outcome == 'win' else 0,
        mvp_id=mvp, mvp_bonus=kind['mvp_bonus'] if mvp else 0,
    )
    key, matches = await ctx.db('duplicate_report_key', draft)
    if matches:
        expected = ', '.join(map(str, matches))
        if params.get('duplicates', '').replace(' ', '') != expected.replace(' ', ''):
            raise UserError('Проверьте похожие отчёты. Для подтверждения укажите их номера в этом порядке — ' + expected)
        draft.duplicate_ack = key
    await asyncio.gather(*(_member(ctx, key) for key in members))
    await _access(ctx, cmd, 'organizer', refresh=True, channel=channel)
    saved = await ctx.db('create_report', draft, expected_config=config)
    if not saved['message_id']:
        try:
            if not await publish_report_message(ctx.client.store, channel, saved):
                raise RuntimeError('Публикация отчёта не подтверждена.')
        except UserError as error:
            raise RuntimeError('Публикация отчёта не подтверждена.') from error
    return f"Отчёт #{saved['id']} сохранён. Каждому участнику начислено {saved['points']} балл."


async def _edit_report(ctx, cmd, report, channel, config):
    params = cmd['params']
    candidate = dict(report)
    if params.get('kind'):
        candidate['type_name'] = _kind(config, params)['name']
    if params.get('date'):
        candidate['occurred_at'] = parse_event_date(params['date'])
    if (params.get('note') and params.get('clearNote')) or (params.get('mvp') and params.get('clearMvp')):
        raise UserError('Выберите замену или очистку поля.')
    if params.get('note') or params.get('clearNote'):
        candidate['note'] = params.get('note', '').strip()
    removed = set(_players(params.get('remove')))
    added = {_discord_id(params['add'])} if params.get('add') else set()
    if removed - set(report['members']) or removed & added:
        raise UserError('Проверьте список удаляемых участников.')
    candidate['members'] = sorted((set(report['members']) - removed) | added)
    if params.get('outcome'):
        candidate['outcome'] = '' if params['outcome'] == 'none' else params['outcome']
    if params.get('mvp'):
        candidate['mvp_id'] = _discord_id(params['mvp'])
        added.add(candidate['mvp_id'])
    elif params.get('clearMvp') or report['mvp_id'] in removed:
        candidate['mvp_id'] = None
    base = report['points'] - report['win_bonus']
    win = report['win_bonus'] if candidate['outcome'] == 'win' else 0
    mvp = report['mvp_bonus'] if candidate['mvp_id'] else 0
    candidate['win_bonus'] = _number(params.get('winBonus') or str(win))
    candidate['mvp_bonus'] = _number(params.get('mvpBonus') or str(mvp))
    candidate['points'] = _number(params.get('points') or str(base)) + candidate['win_bonus']
    await asyncio.gather(*(_member(ctx, key) for key in added))
    await _access(ctx, cmd, 'admin', refresh=True, channel=channel)
    return await ctx.db('edit_report', ctx.guild_id, ctx.actor_id, report['id'], report, candidate,
                        expected_config=config)


async def _report_command(ctx, cmd):
    action, params = cmd['action'], cmd['params']
    level = {'edit_report': 'admin', 'cancel_report': 'manager', 'disable_type': 'manager'}.get(action, 'organizer')
    await _access(ctx, cmd, level)
    data, channel, reports, config = await _reports(ctx)
    if action == 'read':
        return dict(panel=data, message='Отчёты и ставки МП.')
    _check_revision(cmd, data)
    if action in ('set_type', 'disable_type'):
        await _access(ctx, cmd, level, refresh=True, channel=channel, post=False)
    if action == 'set_type':
        values = [_number(params.get(name), optional=True) for name in ('points', 'win', 'mvp')]
        await ctx.db('set_type', ctx.guild_id, ctx.actor_id, params['name'], *values, expected_config=config)
        return dict(message='Ставки сохранены. Изменения применяются к новым отчётам.')
    if action == 'disable_type':
        await ctx.db('disable_type', ctx.guild_id, ctx.actor_id, _kind(config, params)['id'], expected_config=config)
        return dict(message='Вид МП отключён. История сохранена.')
    if not channel:
        raise UserError('Настройте канал отчётов в Discord.')
    target = await _channel(ctx, str(channel.id), post=True)
    if action == 'create_report':
        return dict(message=await _create_report(ctx, cmd, target, config))
    report = reports.get(params.get('number'))
    if not report or report['cancelled_at']:
        raise UserError('Отчёт недоступен.')
    if action == 'edit_report':
        saved = await _edit_report(ctx, cmd, report, target, config)
        message = f"Отчёт #{saved['id']} исправлен. Баллы пересчитаны."
    elif action == 'cancel_report':
        await _access(ctx, cmd, 'manager', refresh=True, channel=target)
        saved = await ctx.db('cancel_report', ctx.guild_id, ctx.actor_id, report['id'], params['reason'],
                             expected=report, expected_config=config)
        message = f"Отчёт #{saved['id']} отменён. Начисления исключены."
    else:
        raise UserError('Недоступное действие.')
    if not await ctx.client.events.update_report_card(ctx.guild, saved):
        message += ' Карточку Discord обновить не удалось.'
    return dict(message=message)


def _payout_forms(sheets, notice):
    channel = field('channel', 'Discord ID текстового канала')
    bank = field('bank', 'Банк в целых долларах', 'number')
    forms = [form('create_sheet', 'Открыть черновик премий', [
        field('week', 'Неделя по Москве', 'select', value='-1', options=[(-1, 'Прошлая'), (0, 'Текущая')]),
        bank, channel, field('minMp', 'Минимум МП для 6-го ранга', 'number', required=False),
        field('minPoints', 'Минимум баллов для 6-го ранга', 'number', required=False),
    ], 'Бот опубликует черновик в указанном канале. Оставьте оба порога пустыми для переноса прошлых рангов.'),
        form('notice_channel', 'Выбрать канал уведомлений о выплатах',
             [dict(channel, value=notice) if notice else channel])]
    draft = []
    approved = []
    for sheet in sheets.values():
        item = (sheet['id'], f"#{sheet['id']} · {display_date(sheet['start_at'])} · $ {sheet['bank']:,}")
        if sheet['state'] == 'prepared':
            draft.append(item)
        elif sheet['state'] in ('approved', 'paid'):
            approved.append(item)
    player = field('player', 'Discord ID участника из ведомости')
    if draft:
        number = field('number', 'Черновик', 'select', options=draft)
        forms.extend([
            form('change_bank', 'Изменить банк', [number, bank]),
            form('edit_player', 'Изменить ранг или состав', [number, player, field(
                'choice', 'Действие', 'select', options=[('5', '5-й ранг'), ('6', '6-й ранг'),
                                                      ('exclude', 'Исключить'), ('restore', 'Вернуть в расчёт')])]),
            form('approve', 'Утвердить ведомость', [number], 'Бот зафиксирует суммы для каждого участника.'),
            form('cancel_sheet', 'Отменить черновик', [number]),
        ])
    if approved:
        number = field('number', 'Ведомость', 'select', options=approved)
        forms.extend([
            form('publish', 'Опубликовать ведомость', [number, channel]),
            form('paid', 'Отметить выплату и сверить роли', [number],
                 'Бот сверит роли 5-го и 6-го рангов. Повтор продолжит сверку. Деньги выдаются вручную.'),
        ])
        if notice:
            forms.append(form('notify', 'Сообщить игроку о выплате', [number, player],
                              'Отправьте уведомление после ручной выдачи премии.'))
    return forms


async def _payouts(ctx):
    guild = ctx.guild_id
    notice = await ctx.db('payout_notice_channel', guild)
    visible = {}
    sheets, rows, details = {}, [], []
    for item in await ctx.db('payout_sheets', guild):
        sheet = await ctx.db('payout_sheet', guild, item['id'])
        key = sheet['draft_channel_id']
        if not sheet['ranked'] or not key:
            continue
        if key not in visible:
            try:
                await _channel(ctx, key)
            except UserError:
                visible[key] = False
            else:
                visible[key] = True
        if not visible[key]:
            continue
        sheets[str(sheet['id'])] = sheet
        limits = ('прошлые ранги' if sheet['rank6_min_mp'] is None and sheet['rank6_min_points'] is None else
                  f"6-й ранг от {sheet['rank6_min_mp'] or 0} МП и {sheet['rank6_min_points'] or 0} балл.")
        rows.append(row(f"#{sheet['id']} · {STATES[sheet['state']]} · $ {sheet['bank']:,}",
                        f"{display_date(sheet['start_at'])} — {display_date(sheet['end_at'])} МСК · {limits}"))
        if sheet['state'] == 'cancelled':
            continue
        notices = {n['user_id']: n for n in await ctx.db('payout_notices', guild, sheet['id'])}
        players = sheet['rows']
        if sheet['state'] == 'prepared':
            players = ranked_payout_preview(sheet['bank'], players)
        for player in players:
            rank = f"{player['rank']}-й ранг" if player['rank'] else 'Без ранга'
            if player['excluded']:
                rank = 'Исключён'
            amount = f"$ {player['amount']:,}" if player['amount'] is not None else '—'
            receipt = notices.get(player['user_id'])
            if receipt:
                amount += ' · ' + ('Ознакомлен' if receipt['acknowledged_at'] else
                                   'Ожидает подтверждения' if receipt['message_id'] else 'Отправка не завершена')
            details.append(row(f"#{sheet['id']} · {player['user_id']}",
                               f"{rank} · {player.get('mp_count', 0)} МП · {player['points']} балл. · {amount}"))
    summary = ('Последние 15 ведомостей. Суммы черновиков предварительные. '
               'В расчёте вес баллов 6-го ранга ×1,5, 5-го ×1. '
               f"Канал уведомлений — {notice or 'не задан'}.")
    if len(rows) + len(details) > 100:
        summary += ' Показана часть состава. Полный состав доступен в Discord.'
    data = panel(summary, rows + details, _payout_forms(sheets, notice))
    week = week_range()
    data['revision'] = digest([data['revision'], sheets, details, week])
    return data, sheets, notice, week


async def _payout_command(ctx, cmd):
    action, params = cmd['action'], cmd['params']
    await _access(ctx, cmd, 'admin')
    data, sheets, notice, week = await _payouts(ctx)
    if action == 'read':
        return dict(panel=data, message='Ведомости премий по рангам.')
    _check_revision(cmd, data)
    guild, store = ctx.guild_id, ctx.client.store
    if action in ('create_sheet', 'publish', 'notice_channel'):
        channel = await _channel(ctx, params.get('channel'), post=True)
        actor = await _access(ctx, cmd, 'admin', refresh=True, channel=channel)
        if action == 'notice_channel':
            await ctx.db('set_payout_notice_channel', guild, ctx.actor_id, str(channel.id), expected=notice)
            return dict(message='Канал уведомлений о выплатах сохранён.')
        if action == 'create_sheet':
            if week != week_range():
                raise UserError('Началась новая неделя. Обновите раздел.')
            if params.get('week') not in ('0', '-1'):
                raise UserError('Выберите текущую или прошлую неделю.')
            sheet = await ctx.db('create_ranked_payout', guild, ctx.actor_id, 'portal:' + cmd['id'],
                                 week_range(int(params['week'])), _number(params.get('bank')), str(channel.id),
                                 rank6_min_mp=_number(params.get('minMp'), optional=True),
                                 rank6_min_points=_number(params.get('minPoints'), optional=True))
            try:
                message = await post_ranked_draft(actor, store, channel, sheet)
            except UserError as error:
                raise RuntimeError('Публикация черновика не подтверждена.') from error
            return dict(message=message)
    sheet = sheets.get(params.get('number'))
    if not sheet:
        raise UserError('Выберите доступную ранговую ведомость.')
    number, revision = sheet['id'], sheet['revision']
    if action == 'publish':
        if sheet['state'] not in ('approved', 'paid'):
            raise UserError('Публикация доступна после утверждения.')
        try:
            return dict(message=await post_ranked_sheet(actor, store, channel, number))
        except UserError as error:
            raise RuntimeError('Публикация ведомости не подтверждена.') from error
    if action == 'notify':
        player = _discord_id(params.get('player'))
        if (not notice or sheet['state'] not in ('approved', 'paid')
                or not any(p['user_id'] == player and not p['excluded'] and p['amount'] for p in sheet['rows'])):
            raise UserError('У этого игрока нет суммы к выдаче или не задан канал уведомлений.')
        channel = await _channel(ctx, notice, post=True)
        member = await _member(ctx, player)
        if not channel.permissions_for(member).view_channel:
            raise UserError('У участника нет доступа к каналу выплат.')
        actor = await _access(ctx, cmd, 'admin', refresh=True, channel=channel)
        if await ctx.db('payout_notice_channel', guild) != notice:
            raise UserError('Канал уведомлений изменился. Обновите раздел.')
        try:
            await send_ranked_notice(actor, store, number, player)
        except UserError as error:
            raise RuntimeError('Уведомление о выплате не подтверждено.') from error
        return dict(message=f'Уведомление о выплате по ведомости #{number} отправлено.')
    channel = await _channel(ctx, sheet['draft_channel_id'], post=True)
    actor = await _access(ctx, cmd, 'admin', refresh=True, channel=channel)
    role_report = ''
    if action == 'change_bank':
        saved = await ctx.db('change_ranked_payout_bank', guild, ctx.actor_id, number, revision,
                             _number(params.get('bank')))
    elif action == 'edit_player':
        saved = await ctx.db('edit_ranked_payout', guild, ctx.actor_id, number, revision,
                             _discord_id(params.get('player')), params.get('choice'))
    elif action == 'cancel_sheet':
        return dict(message=await cancel_payout_draft(actor, store, sheet))
    elif action == 'approve':
        saved = await ctx.db('transition_payout', guild, ctx.actor_id, number, 'approved', revision)
    elif action == 'paid':
        saved, role_report = await complete_ranked_payout(actor, store, sheet)
    else:
        raise UserError('Недоступное действие с ведомостью.')
    message = f"Ведомость #{number} · {STATES[saved['state']]} · $ {saved['bank']:,}. {role_report}"
    try:
        await refresh_payout_draft(actor, store, saved)
    except UserError:
        message += ' Данные сохранены. Карточку Discord обновить не удалось.'
    return dict(message=message.strip())


async def dispatch(ctx, cmd):
    if cmd['section'] == 'reports':
        return await _report_command(ctx, cmd)
    if cmd['section'] == 'payouts':
        return await _payout_command(ctx, cmd)
    raise UserError('Недоступный раздел.')
