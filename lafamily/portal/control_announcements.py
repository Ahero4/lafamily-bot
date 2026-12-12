"""Управление шаблонами и расписаниями штатного планировщика Discord."""
import json
import re

import discord

from lafamily.portal.control_common import digest, field, form, panel, refresh_context, row, text_limit
from lafamily.errors import UserError
from lafamily.modules.announcements import check_role, notice_days, parse_clock, parse_days, text_channel
from lafamily.modules.events.time import display_date, parse_start


def _visible(ctx, channel):
    if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != ctx.guild_id:
        return False
    permissions = channel.permissions_for(ctx.member)
    return permissions.view_channel and permissions.read_message_history


def _visible_record(ctx, record):
    channel = record['channel_id']
    return bool(re.fullmatch(r'[1-9][0-9]{16,19}', channel) and _visible(ctx, ctx.guild.get_channel(int(channel))))


def _id(value):
    if not re.fullmatch(r'[1-9][0-9]{16,19}', value):
        raise UserError('Укажите ID Discord из 17–20 цифр.')
    return int(value)


async def _before_effect(ctx, cmd, channel_id):
    fresh = await refresh_context(ctx, cmd)
    channel = fresh.guild.get_channel(int(channel_id))
    if not _visible(fresh, channel):
        raise UserError('Нет доступа к каналу анонсов.')
    return fresh


async def _destination(ctx, cmd, channel_id, role_id=None):
    try:
        channel = await ctx.guild.fetch_channel(_id(channel_id))
    except (discord.NotFound, discord.Forbidden):
        raise UserError('Канал недоступен.') from None
    await ctx.db('ensure_channel_separation', ctx.guild_id, channel_id)
    ctx = await _before_effect(ctx, cmd, channel_id)
    current = ctx.guild.get_channel(int(channel_id))
    if (not _visible(ctx, channel) or str(channel.id) != channel_id
            or not channel.permissions_for(ctx.member).send_messages
            or not current.permissions_for(ctx.member).send_messages):
        raise UserError('Нужны просмотр канала, доступ к истории и отправка сообщений.')
    bot = text_channel(channel, ctx.guild_id, history=role_id is None)
    if role_id is None:
        if not bot.attach_files:
            raise UserError('Боту нужно право прикреплять файлы в хранилище.')
    else:
        check_role(channel, ctx.guild.get_role(_id(role_id)))
    return ctx


def _text(value, label, maximum):
    value = value.strip()
    if not value or text_limit(value, maximum) != value:
        raise UserError(f'{label} должно содержать от 1 до {maximum} символов.')
    return value


def _description(rows, title, item, extra):
    heading = f"Канал {item['channel_id']} · роль {item['role_id']} · {extra}\n"
    detail = heading + item['body']
    first = text_limit(detail, 1600)
    rows.append(row(title, first))
    if first != detail:
        rows.append(row(title + ' · продолжение', detail[len(first):]))


def _moment(item):
    if item.get('kind') == 'once':
        return display_date(item['starts_at'])
    return f"{notice_days(item['days'])} · {item['clock']}"


def _days(required=True):
    return field('days', 'Дни недели', required=required, placeholder='пн,ср,пт или ежедневно')


def _selection(key, label, options):
    if len(options) > 100:
        return field(key, label + ' (номер из списка)')
    return field(key, label, 'select', options=options)


def _selected(items, value):
    for item in items:
        if str(item['id']) == value:
            return item
    raise UserError('Объект недоступен. Обновите список.')


def _notice_forms(rows, notices):
    forms = [form('notice', 'Создать регулярное оповещение', [
        field('name', 'Название (до 80 символов)'), field('channel', 'ID канала публикации'),
        field('role', 'ID упоминаемой роли'), field('body', 'Описание', 'textarea'),
        _days(), field('clock', 'Время отправки по Москве', 'time')],
        'Оповещение отправляется точно в заданное время, без открытия записи на МП.')]
    options = []
    for item in reversed(notices):
        title = f"№{item['id']} · {item['name'] or 'Оповещение о МП'}"
        options.append((item['id'], title))
        state = 'включено' if item['enabled'] else 'отключено'
        _description(rows, 'Оповещение ' + title, item, f"{_moment(item)} · {state}")
    if options:
        forms.append(form('edit_notice', 'Изменить оповещение', [
            _selection('notice', 'Оповещение', options),
            field('enabled', 'Состояние', 'select', required=False, placeholder='Сохранить прежнее',
                  options=[('yes', 'Включить'), ('no', 'Отключить')]),
            field('role', 'Новый ID упоминаемой роли', required=False),
            field('body', 'Новое описание', 'textarea', required=False), _days(False),
            field('clock', 'Время отправки по Москве', 'time', required=False)],
            'Оставьте поля пустыми, чтобы сохранить прежние значения.'))
    return forms


async def _save_notice(ctx, cmd, notices):
    p = cmd['params']
    if cmd['action'] == 'notice':
        draft = dict(name=_text(p['name'], 'Название', 80), channel_id=p['channel'], role_id=p['role'],
                     body=_text(p['body'], 'Описание', 2000), days=json.dumps(parse_days(p['days'])),
                     clock=parse_clock(p['clock']), enabled=True)
    else:
        draft = _selected(notices, p['notice']).copy()
        if p.get('enabled'):
            draft['enabled'] = p['enabled'] == 'yes'
        if p.get('role'):
            role = ctx.guild.get_role(_id(p['role']))
            if not role or role.is_default() or str(role.guild.id) != ctx.guild_id:
                raise UserError('Выберите конкретную роль сервера, кроме @everyone.')
            draft['role_id'] = p['role']
        if p.get('body'):
            draft['body'] = _text(p['body'], 'Описание', 2000)
        if p.get('days'):
            draft['days'] = json.dumps(parse_days(p['days']))
        if p.get('clock'):
            draft['clock'] = parse_clock(p['clock'])
    if draft['enabled']:
        await _destination(ctx, cmd, draft['channel_id'], draft['role_id'])
    else:
        await _before_effect(ctx, cmd, draft['channel_id'])
    number = await ctx.db('save_recurring_notice', ctx.guild_id, cmd['id'], draft)
    state = 'сохранено' if draft['enabled'] else 'отключено'
    return dict(message=f'Оповещение №{number} {state}.')


async def _overview(ctx):
    stored = await ctx.db('announcement_storage', ctx.guild_id)
    templates = await ctx.db('announcement_templates', ctx.guild_id)
    visible = [t for t in templates if _visible_record(ctx, t)]
    storage = stored['channel_id'] if stored and _visible_record(ctx, stored) else None
    rows = []
    for item in visible:
        _description(rows, f"Шаблон №{item['id']} · {item['name']}", item,
                     'с картинкой' if item['image_ref'] else 'без картинки')
    forms = [
        form('template', 'Сохранить шаблон', [
            field('name', 'Название (до 80 символов)'), field('channel', 'ID канала публикации'),
            field('role', 'ID упоминаемой роли'), field('body', 'Текст анонса', 'textarea'),
            field('image', 'Картинка', 'select', required=False, value='keep',
                  options=[('keep', 'Сохранить прежнюю'), ('clear', 'Убрать')])],
            'Совпадение названия обновляет шаблон для всех его расписаний. Загрузить картинку можно в Discord командой /анонс шаблон.'),
        form('storage', 'Настроить хранилище картинок', [
            field('channel', 'ID служебного канала', value=storage)]),
    ]
    if visible:
        template = _selection('template', 'Шаблон', [(t['id'], t['name']) for t in visible])
        forms.extend([
            form('once', 'Назначить разовое МП', [
                template, field('start', 'Начало по Москве', placeholder='ЧЧ:ММ или ГГГГ-ММ-ДД ЧЧ:ММ')],
                'Без даты используется сегодняшний день. Если до начала 15 минут или меньше либо оно уже прошло, анонс выйдет сразу.'),
            form('weekly', 'Назначить еженедельное МП', [
                template, _days(), field('clock', 'Начало по Москве', 'time')]),
        ])
    notices = [n for n in await ctx.db('recurring_notices', ctx.guild_id) if _visible_record(ctx, n)]
    forms.extend(_notice_forms(rows, notices))
    schedules = await ctx.db('announcement_schedules', ctx.guild_id)
    visible_ids = {t['id'] for t in visible}
    active = {}
    for item in reversed(schedules):
        if item['template_id'] not in visible_ids:
            continue
        label = f"№{item['id']} · {item['name']} · {_moment(item)}"
        rows.append(row(f"Расписание №{item['id']} · {item['name']}",
                        _moment(item) + (' · включено' if item['enabled'] else ' · отключено')))
        if item['enabled']:
            active[str(item['id'])] = item['channel_id'], label
    if active:
        options = [(key, label) for key, (_, label) in active.items()]
        forms.append(form('disable', 'Отключить расписание', [_selection('schedule', 'Расписание', options)],
                          'Чтобы изменить время, отключите прежнее расписание и создайте новое.'))
    summary = 'Время указано по Москве. Анонсы МП выходят за 15 минут до начала.'
    if len(rows) > 100:
        summary += ' Показаны первые 100 строк. Полный список доступен через /анонс список.'
    result = panel(summary, rows, forms)
    result['revision'] = digest([result['revision'], templates, stored, schedules, notices])
    return result, visible, templates, active, notices


async def dispatch(ctx, cmd) -> dict:
    if ctx.level != 'admin':
        raise UserError('Управлять анонсами может только администратор Discord.')
    service = ctx.client.announcements
    action, p = cmd['action'], cmd['params']
    async with service.lock:
        ctx = await refresh_context(ctx, cmd)
        current, visible, templates, active, notices = await _overview(ctx)
        if action == 'read':
            return dict(message='Анонсы загружены.', panel=current)
        if current['revision'] != cmd['revision']:
            raise UserError('Анонсы или права изменились. Обновите раздел.')
        if action in ('notice', 'edit_notice'):
            return await _save_notice(ctx, cmd, notices)
        if action == 'storage':
            await _destination(ctx, cmd, p['channel'])
            await ctx.db('configure_announcement_storage', ctx.guild_id, p['channel'])
            return dict(message='Хранилище картинок сохранено.')
        if action == 'template':
            name = _text(p['name'], 'Название', 80)
            body = _text(p['body'], 'Описание', 2000)
            if any(t['name'] == name and t not in visible for t in templates):
                raise UserError('Этот шаблон недоступен.')
            fresh = await _destination(ctx, cmd, p['channel'], p['role'])
            if any(t['name'] == name and not _visible_record(fresh, t) for t in templates):
                raise UserError('Этот шаблон недоступен.')
            number = await ctx.db('save_announcement_template', ctx.guild_id, name, p['channel'], p['role'],
                                  body, clear_image=p.get('image') == 'clear')
            return dict(message=f'Шаблон №{number} сохранён.')
        if action == 'disable':
            if p['schedule'] not in active:
                raise UserError('Расписание недоступно.')
            await _before_effect(ctx, cmd, active[p['schedule']][0])
            await ctx.db('disable_announcement_schedule', ctx.guild_id, int(p['schedule']))
            return dict(message=f"Расписание №{p['schedule']} отключено.")
        if action not in ('weekly', 'once'):
            raise UserError('Действие недоступно.')
        template = _selected(visible, p['template'])
        await _destination(ctx, cmd, template['channel_id'], template['role_id'])
        if action == 'weekly':
            days = json.dumps(parse_days(p['days']))
            clock = parse_clock(p['clock'])
            number = await ctx.db('create_announcement_schedule', ctx.guild_id, template['id'],
                                  'weekly', None, days, clock)
            return dict(message=f'Расписание №{number} сохранено. Начало в {clock} по Москве.')
        try:
            begins = parse_start(p['start'])
        except OverflowError:
            raise UserError('Проверьте дату начала МП.') from None
        number = await ctx.db('create_announcement_schedule', ctx.guild_id, template['id'],
                              'once', begins, None, None)

    # Планировщик захватит тот же lock и сам проверит, была ли попытка публикации.
    try:
        status = await service.publish_status(number, begins)
    except UserError as error:
        raise RuntimeError('Расписание создано, запуск не подтверждён.') from error
    return dict(message=f'Расписание №{number} сохранено. {status}')
