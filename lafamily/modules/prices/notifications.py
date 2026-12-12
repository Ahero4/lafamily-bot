"""Личные уведомления при достижении выбранного порога обычной цены."""
from datetime import datetime

import discord

from lafamily.storage.async_database import database_call
from lafamily.delivery_failure import delivery_failure, unreachable_recipient
from lafamily.diagnostics import log_error
from lafamily.modules.events.time import MOSCOW
from .parser import LIMITS, price_dm_revision
from .categories import ITEM_ORDER, grouped_price_text
from .delivery_reports import send_admin_delivery_report


def bonus_price_text(report, item, price):
    """Берём бонус у тех же скупщиков, что предлагают лучшую обычную цену."""
    rows = ([(buyer, prices[item]) for buyer, prices in report.buyers.items()]
            if LIMITS[item]['bonus'] is not None else [(None, report.products[item])])
    best_rows = [(buyer, row) for buyer, row in rows
                 if row.base == price and row.bonus is not None]
    if not best_rows:
        return ''
    values = {row.bonus for _, row in best_rows}
    if len(values) == 1:
        return f" (${next(iter(values))})"
    prices = ', '.join(f"№{buyer}: ${row.bonus}" for buyer, row in best_rows)
    return f" ({prices})"


def price_alert_prefix(report, item, price):
    limits = LIMITS[item]
    maximum = f"${limits['base']}"
    if limits['bonus'] is not None:
        maximum += f" (${limits['bonus']})"
    return f'🏆 **{item}: ${price}{bonus_price_text(report, item, price)}** | макс. цена: {maximum}'


async def notify_maximum_prices(store, message, report):
    revision = price_dm_revision(report)
    if not await database_call(store, 'activate_price_dm_revision', str(message.guild.id), str(message.id), revision):
        return
    maxima = {}
    near = {}
    for item, limits in LIMITS.items():
        rows = ([(buyer, prices[item]) for buyer, prices in report.buyers.items()]
                if limits['bonus'] is not None else [(None, report.products[item])])
        best = max(row.base for _, row in rows)
        if best * 100 >= limits['base'] * 95:
            places = ', '.join(f'№{buyer}' if buyer else 'продукты'
                               for buyer, row in rows if row.base == best)
            if best >= limits['base']:
                maxima[item] = (best, places)
            if best <= limits['base']:
                near[item] = (best, places)
    alerts = await database_call(store, 'claim_price_alerts', str(message.guild.id), str(message.id), list(maxima), list(near))
    blocked = set()
    grouped = {}
    for alert in alerts:
        grouped.setdefault((alert['item'], alert['threshold']), []).append(alert)
    for item, mode in sorted(grouped, key=lambda key: ITEM_ORDER[key[0]]):
        users = grouped[item, mode]
        price, places = (near if mode == 'near' else maxima)[item]
        prefix = price_alert_prefix(report, item, price)
        reason = 'цена 95–100% от максимума!' if mode == 'near' else 'достигнут справочный максимум!'
        # Флаги уже сохранены: неоднозначную доставку не повторяем в этом цикле.
        # Ошибка одного получателя не должна останавливать рассылку остальным.
        for alert in users:
            user = alert['user_id']
            if user in blocked:
                await database_call(store, 'finish_price_delivery', alert['attempt_id'], 'failed', 'RecipientUnsubscribed')
                continue
            guild_id = str(message.guild.id)
            if not await database_call(store, 'direct_price_alert_active', guild_id, alert):
                continue
            sending = False
            stage = 'Проверка получателя'
            state, error_type, failure = 'sent', None, None
            try:
                # Кэш без Members Intent может содержать прежние роли участника.
                member = await message.guild.fetch_member(int(user))
                stage = 'Проверка доступа к каналу цен'
                if not message.channel.permissions_for(member).view_channel:
                    state, error_type = 'forbidden', 'ChannelAccessDenied'
                else:
                    if not await database_call(store, 'direct_price_alert_active', guild_id, alert):
                        continue
                    sent_at = datetime.now(MOSCOW).strftime('**%H:%M** %d.%m.%Y МСК')
                    line = f'{prefix} — {reason} Скупщик: **{places}**.'
                    content = (grouped_price_text({item: line}) + f'\nОтправлено: {sent_at}.\n'
                               f'https://discord.com/channels/{message.guild.id}/{message.channel.id}/{message.id}')
                    stage = 'Отправка ЛС'
                    sending = True
                    await member.send(
                        content=content,
                        allowed_mentions=discord.AllowedMentions.none())
            except Exception as error:
                # Включая закрытые DM, уход с сервера, HTTP- и сетевые ошибки.
                error_type = type(error).__name__
                failure = delivery_failure(error, stage)
                if isinstance(error, discord.Forbidden):
                    state = 'forbidden'
                elif isinstance(error, discord.NotFound):
                    state = 'not_found'
                elif sending and (not isinstance(error, discord.HTTPException) or error.status >= 500):
                    state = 'uncertain'
                else:
                    state = 'failed'
                log_error('Не удалось доставить личное уведомление о цене; автоповтор отключён', error)
                if unreachable_recipient(error, stage):
                    removed = await database_call(store, 'finish_unreachable_price_recipient', guild_id, user,
                                                  [alert['attempt_id']], state, error_type, failure)
                    if removed:
                        blocked.add(user)
                    continue
            # Ошибка записи в журнал не считается ошибкой доставки.
            await database_call(store, 'finish_price_delivery', alert['attempt_id'], state, error_type, failure)
    if alerts:
        await send_admin_delivery_report(store, message, alerts[0]['run_id'])
