"""Команды истории, профиля, ведомостей и истории цен."""
import csv
from io import BytesIO, StringIO
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape

import discord
from discord import app_commands

from lafamily.storage.async_database import database_call
from lafamily.command_groups import command_group
from lafamily.confirmations import ConfirmAction
from lafamily.errors import UserError
from lafamily.permissions import require_access_async
from lafamily.modules.events.payout_calculation import MAX_RANK_THRESHOLD
from lafamily.modules.events.payout_notices import payout_notice_destination
from lafamily.modules.events.payout_rank_roles import complete_ranked_payout
from lafamily.modules.events.ranked_payouts import (
    cancel_payout_draft, open_ranked_payout, publish_ranked_payout, ranked_admin_view, refresh_payout_draft,
)
from lafamily.modules.events.time import MOSCOW, display_date, timestamp, week_range
from lafamily.modules.prices.categories import CATEGORIES
from lafamily.modules.prices.parser import LIMITS, PRODUCTS

STATES = {'prepared': 'Подготовлена', 'approved': 'Утверждена', 'paid': 'Выплачена', 'cancelled': 'Отменена'}


def profile_card(member_id, data, subscriptions):
    embed = discord.Embed(title='Профиль участника', description=f'<@{member_id}>', colour=0x5865F2)
    embed.add_field(name='Баллы', inline=False, value=(
        f'**{data["week"]}** за текущую неделю\n**{data["total"]}** за всё время'))
    for scope, prefix in (('за неделю', 'week_'), ('за всё время', '')):
        embed.add_field(name=f'Участие в отчётах {scope}', inline=False, value=(
            f'Участий — **{data[prefix + "events"]}**\n'
            f'Побед — **{data[prefix + "wins"]}**\n'
            f'MVP — **{data[prefix + "mvps"]}**'))
    if subscriptions is not None:
        remaining = set(subscriptions)
        groups = []
        for label, items in (*CATEGORIES, ('Продукты', PRODUCTS)):
            matches = [name for name in items if name in remaining]
            if matches:
                groups.append(f'**{label}** · ' + ', '.join(matches))
                remaining.difference_update(matches)
        if remaining:
            groups.append('**Остальное** · ' + ', '.join(sorted(remaining)))
        embed.add_field(name=f'Подписки скупщика · {len(subscriptions)}', inline=False,
                        value='\n'.join(groups) or 'Пока нет подписок. Выбрать товары можно в разделе «Скупщик».')
    embed.set_footer(text='Баллы — из всех действующих отчётов, включая сборы коровника. '
                          'Участие — по подтверждённым отчётам из /мп создать, кнопки «Создать отчёт» и раздела МП на портале.')
    return embed


def sheet_text(sheet):
    header = (f'**Ведомость #{sheet["id"]} — {STATES[sheet["state"]]}**\n'
              f'{display_date(sheet["start_at"])} — {display_date(sheet["end_at"])} МСК\n'
              f'Банк: ${sheet["bank"]:,}; участников: {len(sheet["rows"])}.')
    if sheet['state'] == 'cancelled':
        return header
    return (header + '\n' +
            '\n'.join(f'<@{r["user_id"]}> — {r["points"]} балл. → ${r["amount"]:,}' for r in sheet['rows'][:15])+
            '\nПолный снимок — в CSV. Статус выплаты — отметка администратора; деньги бот не переводит.')


def sheet_file(sheet):
    output = StringIO(newline='')
    writer = csv.writer(output,delimiter=';')
    header = ['Ведомость', 'Статус', 'Период с', 'Период до', 'Участник', 'Баллы', 'Сумма']
    ranked = sheet.get('ranked')
    if ranked:
        header += ['Ранг', 'Исключён']
    writer.writerow(header)
    for row in sheet['rows']:
        cells = [sheet['id'], STATES[sheet['state']], sheet['start_at'], sheet['end_at'],
                 row['user_id'], row['points'], row['amount']]
        if ranked:
            cells.extend([row['rank'], 'да' if row['excluded'] else 'нет'])
        writer.writerow(cells)
    return discord.File(BytesIO(output.getvalue().encode('utf-8-sig')),filename=f'premii-{sheet["id"]}.csv')


def history_graph(item, rows):
    """Самостоятельный SVG без внешних ресурсов; открывается в браузере."""
    top = max(r['maximum'] for r in rows) or 1
    count = max(1,len(rows)-1)
    points = ' '.join(f'{65+i*650/count:.1f},{290-r["maximum"]*240/top:.1f}' for i,r in enumerate(rows))
    labels = ''.join(f'<text x="{65+i*650/count:.1f}" y="315" font-size="11" text-anchor="middle">{escape(r["day"][5:])}</text>'
                     for i,r in enumerate(rows) if i in {0,len(rows)-1,len(rows)//2})
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="360" viewBox="0 0 800 360">'
           f'<rect width="800" height="360" fill="white"/><g font-family="sans-serif" fill="#222">'
           f'<text x="65" y="27" font-size="18">{escape(item)} — лучшая цена дня, $ (Москва)</text>'
           f'<path d="M65 50V290H740" fill="none" stroke="#888"/>'
           f'<text x="5" y="55">{top}</text><text x="40" y="290">0</text>'
           f'<polyline points="{points}" fill="none" stroke="#5865f2" stroke-width="3"/>{labels}</g></svg>')
    return discord.File(BytesIO(svg.encode()),filename='prices.svg')


def _history_text(value, limit):
    text = discord.utils.escape_markdown(' '.join(value.split()), ignore_links=False)
    text = discord.utils.escape_mentions(text)
    # У эмодзи вне BMP два кодовых элемента в лимите Discord.
    encoded = text.encode('utf-16-le')
    if len(encoded) <= 2 * limit:
        return text
    return encoded[:2 * (limit - 1)].decode('utf-16-le', errors='ignore').rstrip('\\') + '…'


def _history_entry(row):
    cancelled = bool(row['cancelled_at'])
    total = '0 · отменён' if cancelled else f'+{row["awarded"]}'
    lines = [f'**{total}** · {_history_text(row["type_name"], 80)}',
             f'-# Отчёт #{row["id"]} · {display_date(row["occurred_at"])} МСК']
    bonuses = []
    if row['win_bonus']:
        bonuses.append(f'победа +{row["win_bonus"]}')
    if row['mvp_points']:
        bonuses.append(f'MVP +{row["mvp_points"]}')
    if bonuses:
        base_label = 'До отмены: база' if cancelled else 'База'
        lines.append(' · '.join([f'{base_label} {row["base_points"]}', *bonuses]))
    elif cancelled:
        lines.append(f'До отмены: {row["awarded"]}')
    if cancelled:
        reason = _history_text(row['cancel_reason'] or 'без указания причины', 100)
        actor = f' · <@{row["cancelled_by"]}>' if row['cancelled_by'] else ''
        lines.append(f'Причина: {reason}{actor}')
    return '\n'.join(lines)


def register_insights(tree, client, store, guild_id):
    points = command_group(tree,guild_id,'баллы','Баллы семьи')
    prices = command_group(tree,guild_id,'скупщик','Цены и подписки')
    profile = command_group(tree,guild_id,'участник','Карточка участника')
    sheets = app_commands.Group(name='ведомости',description='Сохраняемые ведомости премий',guild_only=True)
    points.add_command(sheets)

    @points.command(name='история',description='Начисления, бонусы и отмены ваших баллов',extras={'access':'all'})
    @app_commands.rename(page='страница')
    async def history(interaction: discord.Interaction,page:app_commands.Range[int,1,10000]=1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await database_call(store,'points_history',str(interaction.guild_id),str(interaction.user.id),(page-1)*5,5)
        entries = '\n\n'.join(_history_entry(row) for row in rows) or 'Записей нет.'
        await interaction.edit_original_response(content=f'**История баллов** · страница {page}\n\n{entries}',
                                                 allowed_mentions=discord.AllowedMentions.none())

    @profile.command(name='профиль',description='Баллы, участие, победы и MVP',extras={'access':'all'})
    @app_commands.rename(member='участник')
    async def participant(interaction:discord.Interaction,member:discord.Member|None=None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        member = member or interaction.user
        data = await database_call(store,'participant_profile',str(interaction.guild_id),str(member.id),week_range())
        selected = None
        if member.id == interaction.user.id:
            selected = await database_call(store,'price_subscriptions',str(interaction.guild_id),str(member.id))
        await interaction.edit_original_response(embed=profile_card(member.id, data, selected),
                                                 allowed_mentions=discord.AllowedMentions.none())

    @sheets.command(name='создать',description='Открыть черновик ведомости премий',extras={'access':'admin'})
    @app_commands.rename(bank='банк', week='неделя',
                         rank6_min_mp='мп-для-6-ранга', rank6_min_points='баллы-для-6-ранга')
    @app_commands.describe(rank6_min_mp='Минимум сыгранных МП для 6-го ранга',
                           rank6_min_points='Минимум баллов для 6-го ранга')
    @app_commands.choices(week=[app_commands.Choice(name='Прошлая',value=-1),app_commands.Choice(name='Текущая',value=0)])
    async def prepare(interaction: discord.Interaction, bank: app_commands.Range[int, 1, 1000000000],
                      week: int = -1, rank6_min_mp: app_commands.Range[int, 0, MAX_RANK_THRESHOLD] | None = None,
                      rank6_min_points: app_commands.Range[int, 0, MAX_RANK_THRESHOLD] | None = None):
        await open_ranked_payout(interaction, store, bank, week,
                                 rank6_min_mp=rank6_min_mp, rank6_min_points=rank6_min_points)

    @sheets.command(name='канал', description='Указать ID канала уведомлений о выплате', extras={'access': 'admin'})
    @app_commands.rename(channel_id='id')
    async def set_notice_channel(interaction: discord.Interaction, channel_id: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, store, 'admin')
        if not (channel_id.isascii() and channel_id.isdigit() and 17 <= len(channel_id) <= 20):
            raise UserError('Укажите числовой ID текстового канала выплат.')
        channel = await payout_notice_destination(interaction, channel_id)
        await database_call(store, 'set_payout_notice_channel', str(interaction.guild_id),
                            str(interaction.user.id), str(channel.id))
        await interaction.edit_original_response(content=f'Канал «Выплаты премии»: <#{channel.id}>.',
                                                 allowed_mentions=discord.AllowedMentions.none())

    @sheets.command(name='опубликовать', description='Показать утверждённую ведомость и подтверждения выплат в текущем канале',
                    extras={'access': 'admin'})
    @app_commands.rename(number='номер')
    async def publish(interaction: discord.Interaction, number: app_commands.Range[int, 1]):
        await publish_ranked_payout(interaction, store, number)

    @sheets.command(name='список',description='Сохранённые ведомости премий',extras={'access':'admin'})
    @app_commands.rename(page='страница')
    async def list_sheets(interaction:discord.Interaction,page:app_commands.Range[int,1,10000]=1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction,store,'admin')
        rows = await database_call(store,'payout_sheets',str(interaction.guild_id),(page-1)*15)
        await interaction.edit_original_response(content='**Ведомости**\n'+('\n'.join(
            f'#{r["id"]} · {display_date(r["start_at"])} · ${r["bank"]:,} · {STATES[r["state"]]}' for r in rows) or 'Нет ведомостей.'))

    @sheets.command(name='посмотреть',description='Снимок премий и полная выгрузка CSV',extras={'access':'admin'})
    @app_commands.rename(number='номер')
    async def view_sheet(interaction:discord.Interaction,number:app_commands.Range[int,1]):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction,store,'admin')
        sheet = await database_call(store,'payout_sheet',str(interaction.guild_id),number)
        if sheet['ranked']:
            payload = await ranked_admin_view(interaction, store, sheet)
            await interaction.edit_original_response(attachments=[sheet_file(sheet)], **payload)
        else:
            await interaction.edit_original_response(content=sheet_text(sheet), attachments=[sheet_file(sheet)],
                                                     allowed_mentions=discord.AllowedMentions.none())

    @sheets.command(name='статус',description='Утвердить, отменить ведомость или отметить выплату',extras={'access':'admin'})
    @app_commands.rename(number='номер',state='статус')
    @app_commands.choices(state=[app_commands.Choice(name=STATES[value], value=value)
                                for value in ('approved', 'paid', 'cancelled')])
    async def status(interaction:discord.Interaction,number:app_commands.Range[int,1],state:str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction,store,'admin')
        sheet = await database_call(store,'payout_sheet',str(interaction.guild_id),number)
        if state == 'cancelled' and sheet['state'] not in ('prepared', 'cancelled'):
            raise UserError('Отменить можно только черновик ведомости.')
        async def apply(current):
            if state == 'cancelled':
                return await cancel_payout_draft(current, store, sheet)
            role_report = ''
            if state == 'paid' and sheet['ranked']:
                updated, role_report = await complete_ranked_payout(current, store, sheet)
            else:
                options = {'revision': sheet['revision']} if sheet['ranked'] else {}
                updated = await database_call(store, 'transition_payout', str(current.guild_id), str(current.user.id),
                                              number, state, **options)
            if updated['ranked']:
                result = f'Ведомость #{number} — {STATES[updated["state"]]}.'
                if role_report:
                    result += f'\n{role_report}'
                try:
                    await refresh_payout_draft(current, store, updated)
                except UserError as error:
                    result += f' {error}'
                return result
            return sheet_text(updated)
        prompt = (f'Отменить черновик ведомости #{number}?' if state == 'cancelled'
                  else f'Ведомость #{number}: ${sheet["bank"]:,}. Отметить «{STATES[state]}»?')
        if state == 'paid' and sheet['ranked']:
            prompt += '\nБот сверит роли 5-го и 6-го рангов по ведомости.'
        await interaction.edit_original_response(content=prompt, view=ConfirmAction(store, interaction, 'admin', apply))

    @prices.command(name='история',description='Динамика цены товара: таблица, CSV и график',extras={'access':'all'})
    @app_commands.rename(item='товар',days='дней')
    async def price_history(interaction:discord.Interaction,item:str,days:app_commands.Range[int,1,30]=30):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if item not in LIMITS:
            raise UserError('Выберите товар из подсказок.')
        settings = await database_call(store, 'price_settings', str(interaction.guild_id))
        if not settings:
            raise UserError('Канал цен ещё не настроен.')
        channel = await interaction.guild.fetch_channel(int(settings['channel_id']))
        if not channel.permissions_for(interaction.user).view_channel:
            raise UserError('Нет доступа к каналу цен.')
        end = datetime.now(MOSCOW).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
        rows = await database_call(store,'price_history_data',str(interaction.guild_id),item,timestamp(end-timedelta(days=days)),timestamp(end))
        if not rows:
            await interaction.edit_original_response(content=f'**История цен · {item}**\nЗа выбранный период нет отчётов по этому товару.')
            return
        output = StringIO(newline=''); writer = csv.writer(output,delimiter=';')
        writer.writerow(['Дата МСК','Минимум','Максимум','Отчётов'])
        writer.writerows((r['day'],r['minimum'],r['maximum'],r['reports']) for r in rows)
        table = '\n'.join(f'{r["day"]}  ·  **${r["minimum"]}–${r["maximum"]}**  ·  отчётов: {r["reports"]}' for r in rows[-15:])
        await interaction.edit_original_response(content=f'**История цен · {item}**\nДиапазон цен за день, по Москве. Показаны дни с данными: {len(rows[-15:])} из {len(rows)}.\n\n{table}\n\nВсе даты — в CSV, график — в SVG.',
            attachments=[discord.File(BytesIO(output.getvalue().encode('utf-8-sig')),filename='prices.csv'),history_graph(item,rows)])

    @price_history.autocomplete('item')
    async def item_choices(interaction,current):
        return [app_commands.Choice(name=i,value=i) for i in LIMITS if current.casefold() in i.casefold()][:25]

    @prices.command(name='проверить-лс',description='Отправить себе тестовое личное сообщение',extras={'access':'all'})
    async def test_private(interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        # Ограничение на пользователя, а не на подписку: тест не меняет её циклы.
        previous = getattr(client,'private_checks',{}).get(interaction.user.id)
        if previous and (now-previous).total_seconds()<60:
            raise UserError('Повторная проверка доступна через минуту.')
        if not hasattr(client,'private_checks'):
            client.private_checks = {}
        client.private_checks[interaction.user.id] = now
        try:
            await interaction.user.send('✅ Проверка ЛС LaFamily: личные сообщения доступны. Это тест, подписки не изменены.',allowed_mentions=discord.AllowedMentions.none())
            text = 'Тестовое ЛС отправлено. Уведомления скупщика также требуют доступа к каналу цен.'
        except discord.Forbidden:
            text = 'Discord отклонил ЛС. Проверьте настройки конфиденциальности и блокировку бота.'
        except Exception:
            text = 'Отправка не подтверждена. Проверьте ЛС; автоматического повтора нет.'
        await interaction.edit_original_response(content=text)

    return {'profile': participant.callback, 'points': history.callback, 'history': price_history.callback, 'test_dm': test_private.callback}
