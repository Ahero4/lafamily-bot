"""Общий контекст и формы управления семьёй через портал."""
import hashlib
import json
import re
from dataclasses import dataclass, replace

import discord

from lafamily.access_roles import role_ids
from lafamily.storage.async_database import database_call
from lafamily.errors import UserError
from lafamily.storage.portal_store import check_command_deadline

ACTION = re.compile(r'[a-z][a-z0-9_]{0,47}')
FIELD = re.compile(r'[a-z][A-Za-z0-9_]{0,47}')
RESERVED_NAMES = {'constructor', 'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable',
                  'toLocaleString', 'toString', 'valueOf'}
FIELD_TYPES = {'text', 'number', 'select', 'textarea', 'date', 'time'}


@dataclass(frozen=True)
class ControlContext:
    client: discord.Client
    guild: discord.Guild
    member: discord.Member
    level: str
    guild_id: str
    actor_id: str

    async def db(self, method, *args, **kwargs):
        if self.client.backups.restoring:
            raise UserError('Идёт восстановление базы. Откройте раздел заново после подключения бота.')
        return await database_call(self.client.store, method, *args, **kwargs)


async def refresh_context(ctx: ControlContext, cmd) -> ControlContext:
    """Обновить права после ожидания блокировки или Discord, до первого изменения."""
    # Локальные вызовы без транспортного конверта уже получили свой контекст.
    # На входе PortalControl оба поля обязательны.
    if 'expiresAt' not in cmd and 'actorDiscordId' not in cmd:
        return ctx
    denied = 'Данные или права изменились. Обновите раздел.'

    def check_ready():
        check_command_deadline(cmd)
        if (not ctx.client.is_ready() or ctx.client.backups.restoring
                or ctx.client.get_guild(int(ctx.guild_id)) is not ctx.guild):
            raise UserError('Сервер семьи сейчас недоступен. Обновите раздел.')

    check_ready()
    if cmd.get('actorDiscordId', ctx.actor_id) != ctx.actor_id or str(ctx.guild.id) != ctx.guild_id:
        raise UserError(denied)
    try:
        member = await ctx.guild.fetch_member(int(ctx.actor_id))
    except (discord.NotFound, discord.Forbidden):
        raise UserError(denied) from None
    if member.bot or str(member.id) != ctx.actor_id or str(member.guild.id) != ctx.guild_id:
        raise UserError(denied)
    if member.guild_permissions.administrator:
        level = 'admin'
    else:
        settings = await ctx.db('settings', ctx.guild_id)
        roles = {str(role.id) for role in member.roles}
        level = next((name for name in ('manager', 'organizer')
                      if roles.intersection(role_ids(settings, name))), None)
    if not level or level != ctx.level:
        raise UserError(denied)
    check_ready()
    return replace(ctx, member=member)


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def text_limit(value, limit):
    # Строковые лимиты на портале измеряются в кодовых единицах UTF-16.
    return str(value).encode('utf-16-le')[:limit * 2].decode('utf-16-le', errors='ignore')


def _value(value, limit):
    text = str(value)
    if text_limit(text, limit) != text:
        raise UserError('Значение поля слишком длинное для портала.')
    return text


def row(title, detail):
    return {'title': text_limit(title, 160), 'detail': text_limit(detail, 1600)}


def field(name, label, type='text', *, required=True, value=None, placeholder=None, options=None):
    if not label or not FIELD.fullmatch(name) or name in RESERVED_NAMES or type not in FIELD_TYPES:
        raise ValueError('Некорректное поле формы.')
    result = dict(name=name, label=text_limit(label, 120), type=type, required=required)
    if value is not None:
        result['value'] = _value(value, 2000)
    if placeholder is not None:
        result['placeholder'] = text_limit(placeholder, 160)
    if options is not None:
        result['options'] = [dict(value=_value(key, 100), label=text_limit(title, 120))
                             for key, title in list(options)[:100]]
    if type == 'select' and not result.get('options'):
        raise ValueError('Укажите варианты выбора.')
    return result


def form(action, label, fields, description=None):
    fields = list(fields)
    if (not label or action == 'read' or not ACTION.fullmatch(action) or len(fields) > 24
            or len({f['name'] for f in fields}) != len(fields)):
        raise ValueError('Некорректная форма.')
    result = dict(action=action, label=text_limit(label, 120), fields=fields)
    if description is not None:
        result['description'] = text_limit(description, 500)
    return result


def panel(summary, rows, forms):
    rows, forms = list(rows), list(forms)
    if len(forms) > 25 or len({f['action'] for f in forms}) != len(forms):
        raise ValueError('Некорректный список действий.')
    data = dict(summary=text_limit(summary, 1000), rows=rows[:100], forms=forms)
    return dict(data, revision=digest(data))
