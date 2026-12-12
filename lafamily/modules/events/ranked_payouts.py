"""Черновик, управление и публикация ведомости по рангам."""

import asyncio
import hashlib
import logging
import time
from weakref import WeakValueDictionary

import discord
from aiohttp import ClientError

from lafamily.storage.async_database import database_call
from lafamily.confirmations import ConfirmAction
from lafamily.errors import UserError
from lafamily.modules.events.payout_calculation import ranked_payout_preview
from lafamily.modules.events.payout_notices import send_ranked_notice
from lafamily.modules.events.time import display_date, week_range
from lafamily.permissions import require_access_async
from lafamily.responses import send_error


logger = logging.getLogger(__name__)


PAGE_SIZE = 20
RANKS = (6, 5)
STATES = {'prepared': 'Черновик', 'approved': 'Утверждена', 'paid': 'Выплачена', 'cancelled': 'Отменена'}
_draft_locks = WeakValueDictionary()
_DISCORD_POST_ERRORS = (discord.HTTPException, discord.RateLimited, ClientError, OSError)


def _lock(guild_id, number):
    key = (guild_id, number)
    lock = _draft_locks.get(key)
    if lock is None:
        lock = _draft_locks[key] = asyncio.Lock()
    return lock


def _money(amount):
    return '$' + f'{amount:,}'


def _pages(rows):
    return max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)


def _page_rows(rows, page):
    start = (page - 1) * PAGE_SIZE
    return rows[start:start + PAGE_SIZE]


async def _require_admin(interaction, store):
    await require_access_async(interaction, store, 'admin')
    if (interaction.guild_id is None or interaction.guild_id != interaction.client.config.guild_id
            or interaction.user.bot):
        raise UserError('Ведомости доступны администраторам сервера семьи.')
    backups = getattr(interaction.client, 'backups', None)
    if backups is not None and backups.restoring:
        raise UserError('База восстанавливается. Повторите действие после запуска бота.')


def _notice_status(notice):
    if not notice:
        return 'Не отправлено'
    if notice['acknowledged_at']:
        return 'Ознакомлен'
    return 'Ожидает подтверждения' if notice['message_id'] else 'Отправка не завершена'


def _row_status(sheet, row, notices):
    if row['excluded']:
        return 'Исключён'
    if row['rank'] is None:
        return 'Ранг не назначен'
    if sheet['state'] in ('prepared', 'cancelled'):
        return f'{row["rank"]}-й ранг'
    if not row['amount']:
        return 'Сумма к выдаче $0'
    return _notice_status(notices.get(row['user_id']))


def _rank_groups(sheet):
    rows = sheet['rows']
    if sheet['state'] == 'prepared':
        rows = ranked_payout_preview(sheet['bank'], rows)
    return {
        rank: [row for row in rows if row['rank'] == rank and not row['excluded']]
        for rank in RANKS
    }


def _summary(sheet):
    lines = [
        f'**Ведомость #{sheet["id"]} · {STATES[sheet["state"]]}**',
        f'{display_date(sheet["start_at"])} — {display_date(sheet["end_at"])} МСК'
        f' · Банк **{_money(sheet["bank"])}**',
    ]
    if sheet['state'] == 'cancelled':
        return '\n'.join(lines)
    lines.append('Общий банк распределяется по баллам с весом ×1,5 для 6-го ранга и ×1 для 5-го.')
    if sheet['state'] == 'prepared':
        unassigned = sum(not row['excluded'] and row['rank'] is None for row in sheet['rows'])
        excluded = sum(row['excluded'] for row in sheet['rows'])
        if unassigned:
            lines.append(f'**Предварительные суммы.** Без ранга: {unassigned}.')
        if excluded:
            lines.append(f'Исключённых игроков: {excluded}.')
    return '\n'.join(lines)


def _rank_table(rank, rows, page, confirmed=None):
    heading = 'Игрок (№ ранга) | Баллы | Сумма премии в $'
    if confirmed is not None:
        heading += ' | Статус'
    lines = [f'**{heading}**']
    for row in _page_rows(rows, page):
        line = f'<@{row["user_id"]}> ({rank}) | {row["points"]:,} | **{_money(row["amount"])}**'
        if confirmed is not None:
            status = '—' if row['amount'] <= 0 else (
                '✅ Выплачено' if row['user_id'] in confirmed else 'Ожидает подтверждения')
            line += f' | {status}'
        lines.append(line)
    if len(lines) == 1:
        lines.append('На этой странице игроков нет.' if rows else 'Нет получателей.')
    if rows:
        points = sum(row['points'] for row in rows)
        bank = sum(row['amount'] for row in rows)
        lines.append(f'\nК выдаче **{_money(bank)}** · {points:,} баллов')
    embed = discord.Embed(title=f'{rank}-й ранг', description='\n'.join(lines))
    if 1 < _pages(rows) and page <= _pages(rows):
        embed.set_footer(text=f'Страница {page} из {_pages(rows)}')
    return embed


def _public_card(sheet, page=1, *, controls=True):
    if sheet['state'] == 'cancelled':
        return dict(content=_summary(sheet), embeds=[], view=None, allowed_mentions=discord.AllowedMentions.none())
    groups = _rank_groups(sheet)
    pages = max(_pages(rows) for rows in groups.values())
    page = max(1, min(page, pages))
    view = None
    prepared = sheet['state'] == 'prepared'
    if controls and (prepared or pages > 1):
        view = discord.ui.View(timeout=None)
        if pages > 1:
            view.add_item(PayoutDraftAction(sheet, page, 'prev', disabled=page == 1))
            view.add_item(PayoutDraftAction(sheet, page, 'next', disabled=page == pages))
        if prepared:
            view.add_item(PayoutDraftAction(sheet, page, 'manage'))
            view.add_item(PayoutDraftAction(sheet, page, 'approve'))
            view.add_item(PayoutDraftAction(sheet, page, 'cancel'))
    return dict(content=_summary(sheet), embeds=[_rank_table(rank, groups[rank], page) for rank in RANKS],
                view=view, allowed_mentions=discord.AllowedMentions.none())


def _publication_page(sheet, groups, page, confirmed):
    embeds = [_rank_table(rank, groups[rank], page, confirmed) for rank in RANKS if page <= _pages(groups[rank])]
    return dict(content=_summary(sheet) if page == 1 else f'**Ведомость #{sheet["id"]} · продолжение**',
                embeds=embeds, allowed_mentions=discord.AllowedMentions.none())


async def _confirmed_recipients(store, guild_id, number):
    notices = await database_call(store, 'payout_notices', guild_id, number)
    return {notice['user_id'] for notice in notices if notice['acknowledged_at']}


def _require_bound_draft(interaction, sheet):
    if (not sheet['ranked'] or str(interaction.channel_id) != sheet['draft_channel_id']
            or interaction.message is None or str(interaction.message.id) != sheet['draft_message_id']
            or interaction.message.author.id != interaction.client.user.id):
        raise UserError('Кнопка не относится к этому черновику ведомости.')


async def _edit_public_card(interaction, sheet, page, *, message=None):
    if message is None:
        channel_id = int(sheet['draft_channel_id'])
        channel = interaction.guild.get_channel_or_thread(channel_id)
        if channel is None:
            channel = await interaction.guild.fetch_channel(channel_id)
        message = channel.get_partial_message(int(sheet['draft_message_id']))
    await message.edit(**_public_card(sheet, page))


async def refresh_payout_draft(interaction, store, sheet):
    """Синхронизирует карточку после обновления ведомости из личного меню."""
    if not sheet['ranked'] or not sheet['draft_message_id']:
        return
    guild_id = str(interaction.guild_id)
    async with _lock(guild_id, sheet['id']):
        latest = await database_call(store, 'payout_sheet', guild_id, sheet['id'])
        try:
            await _edit_public_card(interaction, latest, 1)
        except _DISCORD_POST_ERRORS as error:
            raise UserError('Статус сохранён. Discord пока не обновил публичную карточку.') from error


async def cancel_payout_draft(interaction, store, sheet, *, page=1, message=None):
    await _require_admin(interaction, store)
    guild_id, number = str(interaction.guild_id), sheet['id']
    async with _lock(guild_id, number):
        updated = await database_call(store, 'transition_payout', guild_id, str(interaction.user.id),
                                      number, 'cancelled', revision=sheet['revision'])
        result = f'Ведомость #{number} отменена.'
        if updated['ranked'] and updated['draft_message_id']:
            try:
                await _edit_public_card(interaction, updated, page, message=message)
            except _DISCORD_POST_ERRORS:
                result += ' Discord пока не обновил публичную карточку.'
        return result


async def _defer_admin_post(interaction, store):
    await _require_admin(interaction, store)
    channel = interaction.channel
    if channel is None or not hasattr(channel, 'send'):
        raise UserError('Выберите текстовый канал на сервере семьи.')
    permissions = channel.permissions_for(interaction.guild.me)
    can_send = (permissions.send_messages_in_threads if isinstance(channel, discord.Thread)
                else permissions.send_messages)
    if not (permissions.view_channel and permissions.read_message_history and permissions.embed_links and can_send):
        raise UserError('Боту нужны просмотр канала, чтение истории, отправка сообщений и вставка ссылок.')
    await interaction.response.defer(ephemeral=True, thinking=True)
    return channel


def _post_token(key, sheet):
    snapshot = sheet['approved_at'] if key[3] else sheet['created_at']
    return hashlib.sha256(f'payout-post:{key}:{sheet["request_id"]}:{snapshot}'.encode()).hexdigest()[:24]


def _set_post_marker(payload, number, token):
    embed = payload['embeds'][0]
    footer = embed.footer.text or f'Ведомость #{number}'
    embed.set_footer(text=f'{footer} · {token}')


def _owns_post(message, bot_id, channel_id, token):
    return (message.author.id == bot_id and str(message.channel.id) == channel_id
            and message.embeds and (message.embeds[0].footer.text or '').endswith(f' · {token}'))


async def _publish_part(interaction, store, channel, sheet, part, payload):
    guild_id, channel_id = str(interaction.guild_id), str(channel.id)
    key = (guild_id, sheet['id'], channel_id, part)
    token = _post_token(key, sheet)
    _set_post_marker(payload, sheet['id'], token)
    post = await database_call(store, 'get_payout_post', *key)
    if post and post['message_id']:
        return str(post['message_id']), None

    bot_id = interaction.client.user.id
    message = None
    if post is None:
        latest = await anext(channel.history(limit=1), None)
        post = await database_call(store, 'claim_payout_post', *key, str(latest.id) if latest else '0')
        if post['message_id']:
            return str(post['message_id']), None
    else:
        boundary = discord.Object(id=int(post['search_after']))
        async for candidate in channel.history(limit=None, after=boundary):
            if _owns_post(candidate, bot_id, channel_id, token):
                message = candidate
                break
    if message is None:
        await database_call(store, 'ensure_channel_separation', guild_id, channel_id)
        message = await channel.send(**payload, nonce=f'p{token}')
        if not _owns_post(message, bot_id, channel_id, token):
            raise UserError('Discord вернул другое сообщение при публикации ведомости.')
    message_id = str(message.id)
    await database_call(store, 'bind_payout_post', *key, message_id)
    return message_id, message


async def open_ranked_payout(interaction, store, bank, week, *, rank6_min_mp=None, rank6_min_points=None):
    channel = await _defer_admin_post(interaction, store)
    guild_id, channel_id = str(interaction.guild_id), str(interaction.channel_id)
    sheet = await database_call(
        store, 'create_ranked_payout', guild_id, str(interaction.user.id), str(interaction.id),
        week_range(week), bank, channel_id, rank6_min_mp=rank6_min_mp, rank6_min_points=rank6_min_points,
    )
    content = await post_ranked_draft(interaction, store, channel, sheet)
    await interaction.edit_original_response(content=content, allowed_mentions=discord.AllowedMentions.none())


async def post_ranked_draft(interaction, store, channel, sheet):
    """Публикация общего черновика после проверки доступа и создания ведомости."""
    guild_id, channel_id = str(interaction.guild_id), str(channel.id)
    number = sheet['id']
    async with _lock(guild_id, number):
        sheet = await database_call(store, 'payout_sheet', guild_id, number)
        if sheet['draft_channel_id'] != channel_id:
            raise UserError('Канал не относится к этой ведомости.')
        message = None
        if not sheet['draft_message_id']:
            if sheet['state'] == 'cancelled':
                raise UserError(f'Ведомость #{number} отменена. Создайте новый черновик.')
            # Кнопки появятся после привязки сообщения в БД.
            payload = _public_card(sheet, controls=False)
            payload.pop('view')
            try:
                message_id, message = await _publish_part(interaction, store, channel, sheet, 0, payload)
            except _DISCORD_POST_ERRORS as error:
                raise UserError(f'Черновик #{number} сохранён. Discord не подтвердил публикацию. '
                                'Повторите команду с теми же параметрами в этом канале.') from error
            sheet = await database_call(store, 'bind_payout_draft', guild_id, number, channel_id, message_id)
        link = f'https://discord.com/channels/{guild_id}/{channel_id}/{sheet["draft_message_id"]}'
        try:
            await _edit_public_card(interaction, sheet, 1, message=message)
        except _DISCORD_POST_ERRORS:
            return f'[Ведомость #{number}]({link}) сохранена. Кнопки можно открыть в личном меню ведомости.'
    return f'[Ведомость #{number}]({link}) открыта в этом канале.'


async def publish_ranked_payout(interaction, store, number):
    channel = await _defer_admin_post(interaction, store)
    content = await post_ranked_sheet(interaction, store, channel, number)
    await interaction.edit_original_response(content=content)


async def post_ranked_sheet(interaction, store, channel, number):
    """Публикация утверждённых страниц с прежними маркерами защиты от дублей."""
    guild_id = str(interaction.guild_id)
    first_message_id = None
    async with _lock(guild_id, number):
        sheet = await database_call(store, 'payout_sheet', guild_id, number)
        if not sheet['ranked'] or sheet['state'] not in ('approved', 'paid'):
            raise UserError('Публикация доступна после утверждения ведомости с рангами.')
        confirmed = await _confirmed_recipients(store, guild_id, number)
        groups = _rank_groups(sheet)
        for page in range(1, max(_pages(rows) for rows in groups.values()) + 1):
            payload = _publication_page(sheet, groups, page, confirmed)
            try:
                message_id, _ = await _publish_part(interaction, store, channel, sheet, page, payload)
            except _DISCORD_POST_ERRORS as error:
                raise UserError(f'Discord не подтвердил публикацию страницы {page}. '
                                'Повторите команду в этом канале, чтобы продолжить.') from error
            if first_message_id is None:
                first_message_id = message_id
    link = f'https://discord.com/channels/{interaction.guild_id}/{channel.id}/{first_message_id}'
    return f'[Ведомость #{number}]({link}) опубликована.'


class PayoutPublicationUpdates:
    """Повторяет обновление уже опубликованных страниц по ревизии в SQLite."""

    def __init__(self, client):
        self.client = client
        self.task = None

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def _is_restoring(self):
        return getattr(getattr(self.client, 'backups', None), 'restoring', False)

    async def run(self):
        while True:
            try:
                if self.client.is_ready() and not self._is_restoring():
                    await self.poll()
            except Exception as error:
                logger.warning('Проверка ведомостей будет повторена (%s)', type(error).__name__)
            await asyncio.sleep(3)

    async def poll(self):
        store, guild_id = self.client.store, str(self.client.config.guild_id)
        posts = await database_call(store, 'pending_payout_post_renders', guild_id, time.time())
        for post in posts:
            await self._refresh(post)

    async def _refresh(self, post):
        store = self.client.store
        guild_id, number = post['guild_id'], post['sheet_id']
        channel_id, part, message_id = post['channel_id'], post['part'], post['message_id']
        key = (guild_id, number, channel_id, part)
        binding = (*key, message_id)
        async with _lock(guild_id, number):
            if self._is_restoring():
                return
            sheet = await database_call(store, 'payout_sheet', guild_id, number)
            revision = sheet['post_revision']
            # Подтверждение между чтением ревизии и отправкой оставит запись в очереди.
            confirmed = await _confirmed_recipients(store, guild_id, number)
            payload = _publication_page(sheet, _rank_groups(sheet), part, confirmed)
            token = _post_token(key, sheet)
            if not payload['embeds']:
                logger.warning('Страница %s ведомости #%s отсутствует в расчёте', part, number)
                await database_call(store, 'defer_payout_post_render', *binding, None)
                return
            _set_post_marker(payload, number, token)
            channel = self.client.get_partial_messageable(int(channel_id), guild_id=int(guild_id))
            try:
                async with asyncio.timeout(15):
                    message = await channel.get_partial_message(int(message_id)).fetch()
                    if self._is_restoring():
                        return
                    if str(message.id) != message_id or not _owns_post(message, self.client.user.id, channel_id, token):
                        logger.warning('Публикация ведомости #%s не совпала с сохранённой страницей %s', number, part)
                        await database_call(store, 'defer_payout_post_render', *binding, None)
                        return
                    await message.edit(**payload)
            except _DISCORD_POST_ERRORS as error:
                if self._is_restoring():
                    return
                if isinstance(error, discord.NotFound):
                    logger.warning('Опубликованное сообщение ведомости #%s, страница %s, удалено', number, part)
                    retry_after = None
                else:
                    logger.warning('Обновление ведомости #%s, страницы %s, отложено (%s)',
                                   number, part, type(error).__name__)
                    retry_after = time.time() + 30
                await database_call(store, 'defer_payout_post_render', *binding, retry_after)
                return
            if not self._is_restoring():
                await database_call(store, 'mark_payout_post_rendered', *binding, revision)


class PayoutDraftAction(
    discord.ui.DynamicItem[discord.ui.Button],
    template=(r'laftier:(?P<number>[1-9][0-9]{0,18}):(?P<revision>[0-9]{1,19}):'
              r'(?P<page>[1-9][0-9]{0,17}):(?P<action>prev|next|manage|approve|cancel)'),
):
    LABELS = {'prev': 'Назад', 'next': 'Далее', 'manage': 'Управлять игроками', 'approve': 'Утвердить',
              'cancel': 'Отменить ведомость'}
    STYLES = {'approve': discord.ButtonStyle.success, 'cancel': discord.ButtonStyle.danger}

    def __init__(self, sheet, page, action, *, disabled=False):
        self.number, self.revision, self.page, self.action = sheet['id'], sheet['revision'], page, action
        style = self.STYLES.get(action, discord.ButtonStyle.secondary)
        super().__init__(discord.ui.Button(
            label=self.LABELS[action], custom_id=f'laftier:{self.number}:{self.revision}:{page}:{action}',
            style=style, disabled=disabled,
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        sheet = {'id': int(match['number']), 'revision': int(match['revision'])}
        return cls(sheet, int(match['page']), match['action'])

    async def _confirm_cancel(self, interaction, store, sheet):
        async def apply(current):
            return await cancel_payout_draft(current, store, sheet, page=self.page, message=interaction.message)

        await interaction.edit_original_response(content=f'Отменить черновик ведомости #{self.number}?',
                                                 view=ConfirmAction(store, interaction, 'admin', apply))

    async def callback(self, interaction):
        store = interaction.client.store
        try:
            await _require_admin(interaction, store)
            guild_id = str(interaction.guild_id)
            paging = self.action in ('prev', 'next')
            if paging:
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
            async with _lock(guild_id, self.number):
                sheet = await database_call(store, 'payout_sheet', guild_id, self.number)
                _require_bound_draft(interaction, sheet)
                if paging:
                    delta = -1 if self.action == 'prev' else 1
                    page = self.page + delta if sheet['revision'] == self.revision else self.page
                    await interaction.edit_original_response(**_public_card(sheet, page))
                elif (sheet['state'] != 'prepared'
                      or self.action in ('approve', 'cancel') and self.revision != sheet['revision']):
                    await _edit_public_card(interaction, sheet, self.page, message=interaction.message)
                    raise UserError('Ведомость изменилась. Проверьте актуальную карточку.')
                elif self.action == 'cancel':
                    await self._confirm_cancel(interaction, store, sheet)
                elif self.action == 'approve':
                    await _require_admin(interaction, store)
                    updated = await database_call(
                        store, 'transition_payout', guild_id, str(interaction.user.id),
                        self.number, 'approved', revision=self.revision,
                    )
                    try:
                        await _edit_public_card(interaction, updated, self.page, message=interaction.message)
                    except _DISCORD_POST_ERRORS as error:
                        raise UserError(f'Ведомость #{self.number} утверждена. Не удалось обновить карточку Discord.') from error
                    await interaction.edit_original_response(
                        content=f'Ведомость #{self.number} утверждена. Для уведомлений откройте «Посмотреть ведомость».',
                    )
            if self.action == 'manage':
                view = await PayoutAdminView.create(store, interaction, sheet, public_page=self.page)
                await interaction.edit_original_response(**view.payload())
        except (UserError, *_DISCORD_POST_ERRORS) as error:
            await send_error(interaction, error)


async def ranked_admin_view(interaction, store, sheet):
    await _require_admin(interaction, store)
    notices = await database_call(store, 'payout_notices', str(interaction.guild_id), sheet['id'])
    view = await PayoutAdminView.create(store, interaction, sheet, notices=notices)
    return view.payload()


class PayoutBankModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title='Изменить банк', timeout=300)
        self.view = view
        self.bank = discord.ui.TextInput(default=str(view.sheet['bank']), max_length=10)
        self.add_item(discord.ui.Label(text='Общий банк премии в долларах', component=self.bank))

    async def on_submit(self, interaction):
        value = self.bank.value.strip()
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            raise UserError('Введите банк целым числом от 1 до 1 000 000 000 долларов.')
        await self.view._change_bank(interaction, int(value))

    async def on_error(self, interaction, error):
        await send_error(interaction, error)


class PayoutAdminView(discord.ui.View):
    @classmethod
    async def create(cls, store, interaction, sheet, *, page=1, labels=None, **kwargs):
        page = min(page, _pages(sheet['rows']))
        labels = {} if labels is None else dict(labels)
        if sheet['state'] != 'cancelled':
            semaphore = asyncio.Semaphore(4)

            async def resolve(user_id):
                member = interaction.guild.get_member(int(user_id))
                if member is not None:
                    labels[user_id] = member.display_name
                elif user_id not in labels:
                    async with semaphore:
                        try:
                            member = await interaction.guild.fetch_member(int(user_id))
                        except discord.NotFound:
                            user = interaction.client.get_user(int(user_id))
                            if user is None:
                                try:
                                    user = await interaction.client.fetch_user(int(user_id))
                                except _DISCORD_POST_ERRORS:
                                    return
                            labels[user_id] = user.display_name
                        except _DISCORD_POST_ERRORS:
                            return
                        else:
                            labels[user_id] = member.display_name

            await asyncio.gather(*(resolve(row['user_id']) for row in _page_rows(sheet['rows'], page)))
        return cls(store, interaction, sheet, page=page, labels=labels, **kwargs)

    def __init__(self, store, interaction, sheet, *, page, labels, selected=None, notices=(), public_page=1):
        super().__init__(timeout=600)
        self.store = store
        self.owner_id, self.guild_id = interaction.user.id, interaction.guild_id
        self.sheet, self.selected, self.public_page = sheet, selected, public_page
        self.notices = {notice['user_id']: notice for notice in notices}
        self.page, self.labels = page, labels
        self.rows = _page_rows(sheet['rows'], self.page)
        if self.rows and sheet['state'] != 'cancelled':
            choices = []
            for row in self.rows:
                user_id = row['user_id']
                label = self.labels.get(user_id) or f'Участник · …{user_id[-6:]}'
                choices.append(discord.SelectOption(
                    label=label[:100], value=user_id, description=_row_status(sheet, row, self.notices),
                    default=user_id == selected,
                ))
            select = discord.ui.Select(placeholder='Выберите игрока', options=choices, row=0)
            select.callback = self._select_player
            self.add_item(select)
        if _pages(sheet['rows']) > 1:
            self._button('Назад', self.previous, row=1, disabled=self.page == 1)
            self._button('Далее', self.next_page, row=1, disabled=self.page == _pages(sheet['rows']))
        row = next((row for row in self.rows if row['user_id'] == selected), None)
        if row is not None:
            if sheet['state'] == 'prepared':
                if row['excluded']:
                    self._button('Вернуть в расчёт', self.restore_player, row=2)
                else:
                    self._button('5-й ранг', self.assign_fifth, row=2)
                    self._button('6-й ранг', self.assign_sixth, row=2)
                    self._button('Исключить', self.exclude_player, row=2, style=discord.ButtonStyle.danger)
            elif sheet['state'] in ('approved', 'paid') and not row['excluded'] and row['amount']:
                sent = self.notices.get(row['user_id'], {}).get('message_id')
                self._button('Показать уведомление' if sent else 'Уведомить о выплате', self.notify_player,
                             row=2, style=discord.ButtonStyle.primary)
        if sheet['state'] == 'prepared':
            self._button('Изменить банк', self.open_bank_modal, row=3)
        if sheet['draft_channel_id'] and sheet['draft_message_id']:
            url = f'https://discord.com/channels/{self.guild_id}/{sheet["draft_channel_id"]}/{sheet["draft_message_id"]}'
            self.add_item(discord.ui.Button(label='Открыть карточку ведомости', url=url, row=3))

    def _button(self, label, callback, *, row, disabled=False, style=discord.ButtonStyle.secondary):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        button.callback = callback
        self.add_item(button)

    def payload(self, note=None):
        lines = [_summary(self.sheet)]
        criteria = [
            f'от {self.sheet[key]:,} {unit}'
            for key, unit in (('rank6_min_mp', 'МП'), ('rank6_min_points', 'баллов'))
            if self.sheet.get(key) is not None
        ]
        if criteria:
            lines.append(f'Для 6-го ранга при создании — {" и ".join(criteria)}.')
        lines.append('')
        if note:
            lines.extend((note, ''))
        for row in self.rows:
            prefix = '→ ' if row['user_id'] == self.selected else ''
            amount = f' · {_money(row["amount"])}' if row['amount'] is not None else ''
            count = row.get('mp_count')
            participation = f'{count:,} МП' if count is not None else 'МП —'
            lines.append(f'{prefix}<@{row["user_id"]}> · {row["points"]:,} баллов · {participation}{amount} · '
                         f'{_row_status(self.sheet, row, self.notices)}')
        if not self.rows:
            lines.append('В ведомости нет игроков.')
        embed = discord.Embed(title='Управление ведомостью', description='\n'.join(lines))
        embed.set_footer(text=f'Страница {self.page} из {_pages(self.sheet["rows"])}')
        return dict(content=None, embeds=[embed], view=self, allowed_mentions=discord.AllowedMentions.none())

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id or self.is_finished():
            raise UserError('Откройте своё меню ведомости.')
        await _require_admin(interaction, self.store)
        return True

    async def on_error(self, interaction, error, item):
        await send_error(interaction, error)

    async def _replace(self, interaction, *, page=None, selected=None, sheet=None, note=None):
        sheet = sheet or await database_call(self.store, 'payout_sheet', str(self.guild_id), self.sheet['id'])
        notices = await database_call(self.store, 'payout_notices', str(self.guild_id), sheet['id'])
        view = await PayoutAdminView.create(self.store, interaction, sheet, page=page or self.page,
                                            labels=self.labels, selected=selected, notices=notices,
                                            public_page=self.public_page)
        await interaction.edit_original_response(**view.payload(note))
        self.stop()

    async def _select_player(self, interaction):
        await interaction.response.defer()
        selected, = interaction.data['values']
        if not any(row['user_id'] == selected for row in self.rows):
            raise UserError('Выберите игрока на текущей странице.')
        await self._replace(interaction, selected=selected)

    async def previous(self, interaction):
        await interaction.response.defer()
        await self._replace(interaction, page=max(1, self.page - 1))

    async def next_page(self, interaction):
        await interaction.response.defer()
        await self._replace(interaction, page=self.page + 1)

    async def open_bank_modal(self, interaction):
        await self.interaction_check(interaction)
        await interaction.response.send_modal(PayoutBankModal(self))

    async def _refresh_public_card(self, interaction, sheet):
        if sheet['draft_message_id']:
            try:
                await _edit_public_card(interaction, sheet, self.public_page)
            except _DISCORD_POST_ERRORS:
                return False
        return True

    async def _change_bank(self, interaction, bank):
        await interaction.response.defer()
        guild_id, number = str(self.guild_id), self.sheet['id']
        async with _lock(guild_id, number):
            await self.interaction_check(interaction)
            sheet = await database_call(
                self.store, 'change_ranked_payout_bank', guild_id, str(interaction.user.id), number,
                self.sheet['revision'], bank,
            )
            note = 'Банк ведомости сохранён.'
            if not await self._refresh_public_card(interaction, sheet):
                note += ' Карточку Discord не удалось обновить.'
        await self._replace(interaction, sheet=sheet, selected=self.selected, note=note)

    async def _edit_player(self, interaction, action):
        await interaction.response.defer()
        guild_id = str(self.guild_id)
        async with _lock(guild_id, self.sheet['id']):
            await _require_admin(interaction, self.store)
            sheet = await database_call(
                self.store, 'edit_ranked_payout', guild_id, str(interaction.user.id), self.sheet['id'],
                self.sheet['revision'], self.selected, action,
            )
            note = None
            if not await self._refresh_public_card(interaction, sheet):
                note = 'Данные сохранены. Карточку Discord не удалось обновить.'
        await self._replace(interaction, sheet=sheet, selected=self.selected, note=note)

    async def assign_fifth(self, interaction):
        await self._edit_player(interaction, '5')

    async def assign_sixth(self, interaction):
        await self._edit_player(interaction, '6')

    async def exclude_player(self, interaction):
        await self._edit_player(interaction, 'exclude')

    async def restore_player(self, interaction):
        await self._edit_player(interaction, 'restore')

    async def notify_player(self, interaction):
        await interaction.response.defer()
        await _require_admin(interaction, self.store)
        notice = await send_ranked_notice(interaction, self.store, self.sheet['id'], self.selected)
        status = _notice_status(notice)
        link = f'https://discord.com/channels/{self.guild_id}/{notice["channel_id"]}/{notice["message_id"]}'
        await self._replace(interaction, selected=self.selected, note=f'[{status}]({link})')
