"""Операции Discord, общие для команд и формы отчёта."""

import asyncio
import logging
import time

import aiohttp
import discord

from lafamily.storage.database import Store
from lafamily.storage.async_database import database_call
from lafamily.errors import UserError
from lafamily.diagnostics import log_error
from lafamily.modules.events.models import Draft
from lafamily.modules.events.ui import ReportView, report_embed

logger = logging.getLogger(__name__)


async def sync_report_message(store, message, published: dict):
    # Сетевой запрос мог завершиться после публикации более свежей правки. Сверяем именно карточку.
    visible = report_embed(published)
    while True:
        latest = await database_call(store, "report", published["guild_id"], published["id"])
        expected = report_embed(latest)
        if expected == visible:
            return
        await message.edit(embed=expected, allowed_mentions=discord.AllowedMentions.none())
        visible = expected


async def publish_report_message(store, channel, report: dict) -> bool:
    guild_id, number = report["guild_id"], report["id"]
    # Первая отправка и восстановление делят один допуск на публикацию.
    if not await database_call(store, "claim_report_recovery", guild_id, number):
        return False
    try:
        message = await channel.send(embed=report_embed(report), allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as error:
        if 400 <= error.status < 500 and error.status != 408:
            await database_call(store, "release_report_recovery", guild_id, number)
        raise
    await database_call(store, "attach_message", guild_id, number, str(message.id))
    await sync_report_message(store, message, report)
    return True


class EventService:
    def __init__(self, store: Store):
        self.store = store
        self.views: dict[tuple[str, str], ReportView] = {}

    async def channel(self, guild: discord.Guild, channel_id: str, *, allow_thread=False):
        await database_call(self.store, 'ensure_channel_separation', str(guild.id), channel_id)
        try:
            channel = await guild.fetch_channel(int(channel_id))
            me = guild.me
        except discord.DiscordException as error:
            raise UserError("Канал отчётов недоступен. Попросите администратора проверить /бот настройки.") from error
        if not isinstance(channel, discord.TextChannel) and not (allow_thread and isinstance(channel, discord.Thread)):
            raise UserError("Для отчётов нужен обычный текстовый канал.")
        if me is None:
            raise UserError("Информация о правах бота ещё не загружена. Повторите действие после подключения.")
        permissions = channel.permissions_for(me)
        can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
        if not (permissions.view_channel and can_send and permissions.embed_links):
            raise UserError("Боту нужны права просмотра канала, отправки сообщений и вставки ссылок.")
        return channel

    def new_view(self, draft: Draft) -> ReportView:
        key = (draft.guild_id, draft.organizer_id)
        previous = self.views.get(key)
        if previous:
            if previous.lock.locked():
                raise UserError("Предыдущий отчёт ещё сохраняется. Дождитесь результата.")
            previous.finish()
        view = ReportView(self, draft)
        self.views[key] = view
        return view

    async def new_view_async(self, draft: Draft) -> ReportView:
        previous = self.views.get((draft.guild_id, draft.organizer_id))
        if previous and previous.persisted:
            if previous.lock.locked():
                raise UserError("Предыдущий отчёт ещё сохраняется. Дождитесь результата.")
            async with previous.lock:
                await previous.delete_snapshot()
        # Регистрируем замену до сетевого ожидания, чтобы поздний запрос оставался текущим.
        view = self.new_view(draft)
        if previous:
            await previous.retire("Черновик заменён новым. Используйте новое сообщение /мп создать.")
        if view.finished:
            raise UserError("Черновик уже заменён более новым запросом. Используйте последний отчёт.")
        return view

    async def publish_draft(self, interaction: discord.Interaction, draft: Draft):
        original = await interaction.original_response()
        view = await self.new_view_async(draft)
        async with view.lock:
            expires_at = (view.expires_at if draft.is_direct
                          else time.time() + max(0, view.expires_at - time.monotonic()))
            try:
                await database_call(self.store, "begin_report_draft", draft, str(interaction.channel_id),
                                    str(original.id), expires_at, needs_refresh=True)
            except BaseException:
                view.finish()
                raise
            view.persisted = True
            view.publication_pending = view.needs_refresh = True
            view.message = interaction.channel.get_partial_message(original.id)
            view.bind(interaction)
            payload = view.payload()
            try:
                await interaction.edit_original_response(**payload)
            except (discord.HTTPException, aiohttp.ClientError, OSError):
                # Discord мог показать карточку до того, как SDK получил ответ и привязал View.
                if draft.is_direct:
                    interaction.client.add_view(view, message_id=original.id)
                raise
            await view.mark_shown()

    async def restore(self, client):
        guild_id = client.config.guild_id
        if client.startup_notice:
            await database_call(self.store, "clear_report_drafts", str(guild_id))
            return
        for row in await database_call(self.store, "open_report_drafts", str(guild_id)):
            draft = row["draft"]
            remaining = None if draft.is_direct else row["expires_at"] - time.time()
            if remaining is not None and remaining <= 0:
                continue
            view = self.new_view(draft)
            view.persisted = True
            view.timeout = None
            if remaining is not None:
                view.expires_at = time.monotonic() + remaining
            view.page = row["page"]
            view.roster_revision = row["revision"]
            view.pending = row["pending"]
            view.publication_pending = True
            view.needs_refresh = row["needs_refresh"]
            channel = client.get_partial_messageable(int(row["card_channel_id"]), guild_id=guild_id)
            view.message = channel.get_partial_message(int(row["message_id"]))
            view.payload()
            view.bind(None)
            client.add_view(view, message_id=view.message.id)

    async def resume_publications(self, client):
        for view in list(self.views.values()):
            if not view.publication_pending or not view.message:
                continue
            async with view.lock:
                if not view.publication_pending or view.finished or time.monotonic() >= view.expires_at:
                    continue
                try:
                    message = await view.message.fetch()
                    if message.author.id == client.user.id:
                        if message.flags.loading and view.needs_refresh and not message.components:
                            await view.edit_layout(message.edit)
                            continue
                        layout = discord.ui.LayoutView.from_message(message)
                        if any(getattr(item, "custom_id", None) == view.discard.custom_id
                               for item in layout.walk_children()):
                            old_hint = ('Черновик действует 1 час. '
                                        'При подтверждении баллы получат только участники состава.')
                            if view.draft.is_direct and any(
                                isinstance(item, discord.ui.TextDisplay) and old_hint in item.content.splitlines()
                                for item in layout.children
                            ):
                                await view.edit_layout(message.edit)
                            view.publication_pending = False
                            continue
                    await view.delete_snapshot()
                    view.finish()
                except discord.NotFound:
                    await view.delete_snapshot()
                    view.finish()
                except (discord.HTTPException, aiohttp.ClientError, OSError) as error:
                    log_error("Не удалось проверить публикацию черновика", error)

    async def deleted(self, guild_id, message_ids):
        for view in list(self.views.values()):
            if view.draft.guild_id == str(guild_id) and view.message and view.message.id in message_ids:
                async with view.lock:
                    await view.delete_snapshot()
                    view.finish()

    async def confirm(self, interaction: discord.Interaction, view: ReportView) -> str:
        draft = view.draft
        if getattr(view, "pending", []):
            raise UserError("Не все заявки проверены. Подтвердите или отклоните оставшиеся заявки перед сохранением.")
        if draft.win_enabled and draft.outcome not in ("win", "no_win"):
            raise UserError("Выберите результат в меню подтверждения: Победа или Без победы.")
        if not draft.members:
            raise UserError("Сначала выберите хотя бы одного участника.")
        if draft.mvp_id and draft.mvp_id not in draft.members:
            raise UserError("MVP отсутствует в составе. Добавьте его в состав или измените MVP в меню подтверждения.")
        channel = await self.channel(interaction.guild, draft.channel_id)

        async def fetch_member(member_id):
            try:
                return await interaction.guild.fetch_member(int(member_id))
            except discord.DiscordException:
                return None

        # Проверяем состав адресно: привилегированный Server Members Intent не нужен.
        members = await asyncio.gather(*(fetch_member(member_id) for member_id in draft.members))
        if any(member is None or member.bot for member in members):
            raise UserError("Часть состава недоступна на сервере. Очистите состав и выберите участников заново.")
        draft.enforce_duplicates = True
        if getattr(view, "persisted", False):
            report = await database_call(self.store, "create_report", draft, require_open_draft=True)
        else:
            report = await database_call(self.store, "create_report", draft)
        view.finish()
        # Сначала сохраняем начисление. Сбой публикации не должен потерять отчёт.
        published = False
        try:
            published = bool(report["message_id"]) or await publish_report_message(self.store, channel, report)
            if not published:
                latest = await database_call(self.store, "report", draft.guild_id, report["id"])
                published = bool(latest["message_id"])
        except Exception as error:
            log_error(f"Отчёт #{report['id']} сохранён; ошибка публикации", error)
        content = f"Отчёт #{report['id']} сохранён. Каждому из {len(report['members'])} участников начислено {report['points']} очк."
        if report.get('mvp_id'):
            content += f" MVP <@{report['mvp_id']}> дополнительно: +{report['mvp_bonus']} очк."
        if not published:
            content += " Опубликовать сообщение не удалось. Повторно подавать отчёт не нужно; используйте /мп посмотреть."
        return content

    async def update_cancelled(self, guild: discord.Guild, report: dict) -> bool:
        return await self.update_report_card(guild, report)

    async def update_report_card(self, guild: discord.Guild, report: dict) -> bool:
        barn = 'barn_amount' in report
        if not report["message_id"] and not barn:
            return False
        try:
            channel = await self.channel(guild, report["channel_id"], allow_thread=barn)
            if not report['message_id']:
                # Старые карточки коровника не сохраняли ID. Ищем только пост этого бота с точным номером.
                title = f"🐄 Коровник — сбор #{report['id']}"
                async for message in channel.history(limit=None):
                    if message.author.id == guild.me.id and message.embeds and message.embeds[0].title in (title, title+' — отменён'):
                        report['message_id'] = str(message.id)
                        await database_call(self.store, 'attach_message', report['guild_id'], report['id'], report['message_id'])
                        break
                if not report['message_id']:
                    return False
            message = channel.get_partial_message(int(report["message_id"]))
            latest = await database_call(self.store, "report", report["guild_id"], report["id"])
            await message.edit(embed=report_embed(latest), allowed_mentions=discord.AllowedMentions.none())
            await sync_report_message(self.store, message, latest)
            return True
        except (discord.DiscordException, OSError, UserError) as error:
            log_error(f"Не удалось обновить карточку отчёта #{report['id']}", error)
            return False

    def close(self):
        for view in list(self.views.values()):
            view.finish()
