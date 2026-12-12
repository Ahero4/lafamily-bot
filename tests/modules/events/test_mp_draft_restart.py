import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.components import _component_factory

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.time import timestamp


GUILD = 111111111111111111
ACTOR = 222222222222222222
CHANNEL = 444444444444444444
REPORT_CHANNEL = 444444444444444445
MESSAGE = 555555555555555555
BOT = 666666666666666666
ROSTER = [333333333333333330 + index for index in range(8)]


class DraftRestartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "restart.sqlite"
        self.bot = self.store = None
        self.addAsyncCleanup(self.stop)
        self.published = SimpleNamespace(id=MESSAGE + 1, edit=AsyncMock())
        self.report_channel = SimpleNamespace(send=AsyncMock(return_value=self.published))
        self.guild = SimpleNamespace(id=GUILD, fetch_member=AsyncMock(
            side_effect=lambda member_id: SimpleNamespace(id=member_id, bot=False)))
        self.author = SimpleNamespace(id=BOT, bot=True)
        self.message = SimpleNamespace(id=MESSAGE, guild=self.guild, author=self.author,
                                       flags=SimpleNamespace(components_v2=True, loading=False),
                                       interaction_metadata=SimpleNamespace(
                                           user=SimpleNamespace(id=ACTOR),
                                           type=discord.InteractionType.application_command),
                                       components=[])
        self.channel = SimpleNamespace(id=CHANNEL, guild=self.guild,
                                       get_partial_message=lambda _: self.message)
        self.message.channel = self.channel
        self.message.edit = AsyncMock(side_effect=self.edit)
        self.message.fetch = AsyncMock(return_value=self.message)
        await self.start()
        self.store.configure(str(GUILD), str(ACTOR), str(REPORT_CHANNEL), "organizer", "manager")
        self.kind = self.store.set_type(str(GUILD), str(ACTOR), "Семейное МП", 12, win_bonus=3, mvp_bonus=7)

    async def start(self, *, partial_channel=None):
        self.store = Store(self.path)
        self.bot = FamilyBot(Config("test-token", BOT, GUILD, self.path), self.store)
        self.bot._connection.user = self.author
        self.bot.tree.sync = AsyncMock(return_value=[])
        self.bot.events.channel = AsyncMock(return_value=self.report_channel)
        self.bot.get_partial_messageable = MagicMock(return_value=partial_channel or self.channel)
        self.bot.get_guild = MagicMock(return_value=self.guild)
        self.bot.fetch_channel = AsyncMock(return_value=self.channel)
        self.guild.get_channel_or_thread = MagicMock(return_value=self.channel)
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.channel.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True))
        await self.bot.setup_hook()

    async def stop(self):
        if self.bot is not None:
            await self.bot.close()
            self.bot = None
        if self.store is not None:
            self.store.close()
            self.store = None

    async def edit(self, *, view=None, store_view=True, **kwargs):
        if view is not None:
            self.message.flags.loading = False
            self.message.components = [_component_factory(component) for component in view.to_components()]
            if store_view and not view.is_finished() and view.is_dispatchable():
                self.bot._connection.store_view(view, self.message.id)
        return self.message

    def interaction(self, *, roles=("organizer",), actor=ACTOR, custom_id=None):
        response = SimpleNamespace(type=None, defer=AsyncMock(), send_message=AsyncMock())
        response.is_done = lambda: response.defer.await_count > 0 or response.send_message.await_count > 0
        return SimpleNamespace(client=self.bot, guild=self.guild, guild_id=GUILD,
                               type=discord.InteractionType.component, extras={},
                               channel=self.channel, channel_id=CHANNEL,
                               user=SimpleNamespace(id=actor, roles=[SimpleNamespace(id=role) for role in roles],
                                                    bot=False),
                               permissions=discord.Permissions.none(), response=response,
                               message=self.message, original_response=AsyncMock(return_value=self.message),
                               edit_original_response=AsyncMock(side_effect=self.edit),
                               followup=SimpleNamespace(send=AsyncMock()),
                               data={"custom_id": custom_id, "component_type": 2})

    async def invoke_draft(self, interaction):
        group = self.bot.tree.get_command("мп", guild=discord.Object(id=GUILD))
        command = group.get_command("создать")
        await command.callback(group, interaction, kind=str(self.kind["id"]), note="Примечание")

    async def create_draft(self):
        interaction = self.interaction()
        await self.invoke_draft(interaction)
        view = interaction.edit_original_response.await_args.kwargs["view"]
        members = [MagicMock(spec=discord.Member, id=member, bot=False) for member in ROSTER]
        await view.dispatch("add", self.interaction(), members)
        await view.dispatch("outcome", self.interaction(), "win")
        await view.dispatch("mvp", self.interaction(), [members[0]])
        return view

    async def click(self, custom_id, *, edit_error=None, **kwargs):
        interaction = self.interaction(custom_id=custom_id, **kwargs)
        if edit_error is not None:
            interaction.edit_original_response.side_effect = edit_error
        view_store = self.bot._connection._view_store
        tasks = []
        with patch.object(view_store, "add_task", side_effect=tasks.append):
            view_store.dispatch_view(discord.ComponentType.button.value, custom_id, interaction)
        on_interaction = getattr(self.bot, "on_interaction", None)
        if on_interaction is not None:
            await on_interaction(interaction)
        for task in tasks:
            await task
        self.assertEqual(interaction.response.defer.await_count + interaction.response.send_message.await_count, 1,
                         "Кнопка карточки должна получить ровно один ответ")
        return interaction

    def public_card_text(self):
        return self.message.components[0].content

    def assert_private_reply(self, interaction):
        if interaction.followup.send.await_count:
            self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        elif interaction.response.send_message.await_count:
            self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
        else:
            self.fail("Бот должен ответить на действие лично")

    async def test_original_confirmation_after_restart_saves_full_report_once(self):
        view = await self.create_draft()
        confirm = view.confirm.custom_id
        request_id = view.draft.request_id
        await self.stop()
        await self.start()

        visible_components = self.message.components
        self.assert_private_reply(await self.click(confirm, roles=()))
        self.assert_private_reply(await self.click(confirm, actor=ROSTER[0]))
        self.assertIs(self.message.components, visible_components)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)

        await self.click(confirm, roles=("manager",), actor=ROSTER[0])
        self.assertIn("сохранён", self.public_card_text())
        self.message.components = visible_components  # Повтор события со старой карточкой.
        await self.click(confirm)
        self.message.components = visible_components
        expired_token = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                                         {"code": 10015, "message": "Unknown Webhook"})
        await self.click(view.discard.custom_id, edit_error=expired_token)
        self.message.edit.assert_awaited_once()
        self.assertIn("уже сохранён", self.public_card_text())
        row, = self.store.db.execute("SELECT id FROM reports WHERE request_id=?", (request_id,))
        report = self.store.report(str(GUILD), row["id"])
        self.assertCountEqual(report["members"], [str(member) for member in ROSTER])
        self.assertEqual((report["points"], report["win_bonus"], report["mvp_id"], report["mvp_bonus"]),
                         (15, 3, str(ROSTER[0]), 7))
        self.assertEqual(report["note"], "Примечание")
        self.assertEqual(report["organizer_id"], str(ACTOR))
        self.report_channel.send.assert_awaited_once()

    async def test_original_discard_after_restart_closes_without_credit(self):
        view = await self.create_draft()
        discard, confirm = view.discard.custom_id, view.confirm.custom_id
        visible_components = self.message.components
        await self.stop()
        await self.start()

        self.assert_private_reply(await self.click(discard, actor=ROSTER[0]))
        self.assertIs(self.message.components, visible_components)
        await self.click(discard)
        self.assertIn("Черновик отменён", self.public_card_text())
        self.assertEqual(len(self.message.components), 1)
        await self.stop()
        await self.start()
        self.message.components = visible_components
        self.assert_private_reply(await self.click(confirm))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)
        self.report_channel.send.assert_not_awaited()

    async def test_legacy_card_without_snapshot_can_be_discarded(self):
        view = await self.create_draft()
        discard, confirm = view.discard.custom_id, view.confirm.custom_id
        visible_components = self.message.components
        await self.stop()
        self.path = self.path.with_name("legacy.sqlite")
        await self.start()
        self.store.configure(str(GUILD), str(ACTOR), str(REPORT_CHANNEL), "organizer", "manager")

        self.assert_private_reply(await self.click(confirm))
        self.assert_private_reply(await self.click(discard, actor=ROSTER[0]))
        self.assertIs(self.message.components, visible_components)
        await self.click(discard, edit_error=OSError("Discord interaction token rejected"))
        self.message.edit.assert_awaited_once()
        self.assertIn("закрыта", self.public_card_text())
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)

    async def test_portal_withdrawal_from_restored_draft_with_partial_channel(self):
        await self.create_draft()
        await self.stop()
        partial = MagicMock(spec=discord.PartialMessageable, id=CHANNEL)
        partial.get_partial_message.return_value = SimpleNamespace(id=MESSAGE, channel=partial,
                                                                  edit=self.message.edit,
                                                                  fetch=self.message.fetch)
        await self.start(partial_channel=partial)
        portal = self.bot.portal_sync
        portal.channels = {str(CHANNEL)}
        self.assertEqual(portal.draft_snapshots(), [])
        await self.bot.events.resume_publications(self.bot)
        restored, = portal.draft_snapshots()
        self.assertCountEqual(restored["going"], [str(member) for member in ROSTER])

        await portal.command({"id": "withdraw-after-restart", "eventId": restored["id"],
                              "discordId": str(ROSTER[0]), "choice": "no",
                              "expiresAt": "2099-01-01T00:00:00Z"})
        remaining, = portal.draft_snapshots()
        self.assertCountEqual(remaining["going"], [str(member) for member in ROSTER[1:]])
        receipt, = self.store.portal_batch(str(GUILD))["results"]
        self.assertTrue(receipt["ok"])

    async def test_failed_card_edit_requires_fresh_review_after_restart(self):
        view = await self.create_draft()
        confirm = view.confirm.custom_id
        failed = self.interaction()
        failed.edit_original_response.side_effect = OSError("Discord edit did not return a response")
        with self.assertRaises(OSError):
            await view.dispatch("clear", failed)
        await self.stop()
        await self.start()

        await self.click(confirm)
        self.assertIn("подтвердите ещё раз", self.public_card_text())
        self.assertIn(f"Состав: {len(ROSTER)}/100", self.public_card_text())
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)
        await self.click(confirm)
        self.report_channel.send.assert_awaited_once()

    async def test_direct_draft_from_previous_release_survives_old_deadline(self):
        view = await self.create_draft()
        request_id = view.draft.request_id
        self.message.components[0].content = self.public_card_text().replace(
            "Черновик открыт до подтверждения, отмены или замены.", "Черновик действует 1 час.")
        self.assertIn("Черновик действует 1 час", self.public_card_text())
        self.store.db.execute("UPDATE report_drafts SET expires_at=? WHERE request_id=?",
                              (time() - 86400, request_id))
        await self.stop()
        await self.start()

        self.assertIsNotNone(self.store.db.execute(
            "SELECT request_id FROM report_drafts WHERE request_id=?", (request_id,)).fetchone(),
            "Старый часовой срок не должен удалить снимок прямого черновика")
        await self.bot.events.resume_publications(self.bot)
        self.assertNotIn("Черновик действует 1 час", self.public_card_text())
        await self.click(f"mp:page:{request_id}:1")
        self.assertIn("страница 2/2", self.public_card_text())
        await self.click(view.confirm.custom_id)
        self.assertIn("сохранён", self.public_card_text())
        number = self.store.report_number_by_request(str(GUILD), request_id)
        self.assertCountEqual(self.store.report(str(GUILD), number)["members"], [str(member) for member in ROSTER])
        self.report_channel.send.assert_awaited_once()

    async def test_commands_report_invalid_event_type_without_a_database_error(self):
        group = self.bot.tree.get_command("мп", guild=discord.Object(id=GUILD))
        invalid_id = str(2**63)
        with self.assertRaisesRegex(UserError, "Выберите активный вид МП"):
            await group.get_command("создать").callback(group, self.interaction(), kind=invalid_id)
        types = group.get_command("виды")
        with self.assertRaisesRegex(UserError, "Выберите активный вид МП"):
            await types.get_command("отключить").callback(group, self.interaction(roles=("manager",)), kind=invalid_id)
        now = datetime.now(UTC)
        event = self.store.create_planned_event(str(GUILD), str(ACTOR), "planning-test", str(CHANNEL),
                                                "МП", timestamp(now - timedelta(hours=1)), 10,
                                                now=now - timedelta(hours=2))
        planned = group.get_command("запись").get_command("отчёт")
        with self.assertRaisesRegex(UserError, "Выберите активный вид МП"):
            await planned.callback(self.interaction(), number=event["id"], kind="²")
        self.assertIsNotNone(self.store.event_type(str(GUILD), self.kind["id"]))

    async def test_old_draft_hint_is_retried_after_failed_edit(self):
        view = await self.create_draft()
        self.message.components[0].content = self.public_card_text().replace(
            "Черновик открыт до подтверждения, отмены или замены.", "Черновик действует 1 час.")
        await self.stop()
        await self.start()

        self.message.edit.side_effect = OSError("temporary Discord error")
        await self.bot.events.resume_publications(self.bot)
        self.assertIn("Черновик действует 1 час", self.public_card_text())

        self.message.edit.side_effect = self.edit
        await self.bot.events.resume_publications(self.bot)
        self.assertNotIn("Черновик действует 1 час", self.public_card_text())
        self.assertEqual(self.bot.events.views[(str(GUILD), str(ACTOR))].draft.request_id, view.draft.request_id)

    async def test_legacy_pagination_without_snapshot_receives_reply_and_can_close(self):
        view = await self.create_draft()
        next_page = f"mp:page:{view.draft.request_id}:1"
        await self.stop()
        self.path = self.path.with_name("missing-snapshot.sqlite")
        await self.start()
        self.store.configure(str(GUILD), str(ACTOR), str(REPORT_CHANNEL), "organizer", "manager")

        original = self.message.components
        self.assert_private_reply(await self.click(next_page))
        self.assertIs(self.message.components, original)
        await self.click(view.discard.custom_id)
        self.assertIn("закрыта", self.public_card_text())
        self.report_channel.send.assert_not_awaited()

    async def test_direct_draft_stays_open_after_a_day_without_restart(self):
        view = await self.create_draft()
        self.assertIsNone(view.timeout)
        self.assertIsNone(view.expiry_handle)
        self.assertNotIn("Черновик действует 1 час", self.public_card_text())
        tomorrow = SimpleNamespace(monotonic=lambda: monotonic() + 86400)
        with patch("lafamily.modules.events.ui.time", tomorrow), patch("lafamily.portal.portal_sync.time", tomorrow):
            self.bot.portal_sync.channels = {str(CHANNEL)}
            snapshot, = self.bot.portal_sync.draft_snapshots()
            self.assertCountEqual(snapshot["going"], [str(member) for member in ROSTER])
            await self.click(view.discard.custom_id)
        self.assertIn("Черновик отменён", self.public_card_text())
        self.report_channel.send.assert_not_awaited()

    async def test_pending_confirm_blocks_simultaneous_discard(self):
        view = await self.create_draft()
        started, release = asyncio.Event(), asyncio.Event()

        async def wait_on_channel(*args):
            started.set()
            await release.wait()
            return self.report_channel

        self.bot.events.channel.side_effect = wait_on_channel
        confirm = asyncio.create_task(self.click(view.confirm.custom_id))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            discard = await self.click(view.discard.custom_id)
            self.assert_private_reply(discard)
            discard.edit_original_response.assert_not_awaited()
        finally:
            release.set()
            await confirm

        self.assertIn("сохранён", self.public_card_text())
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)
        self.report_channel.send.assert_awaited_once()

    async def test_old_remove_button_replies_while_new_roster_is_being_published(self):
        view = await self.create_draft()
        old_remove = f"mp:remove:{view.draft.request_id}:{ROSTER[0]}:{view.roster_revision}"
        started, release = asyncio.Event(), asyncio.Event()

        async def hold_card_edit(**payload):
            started.set()
            await release.wait()
            await self.edit(**payload)

        clearing = self.interaction()
        clearing.edit_original_response.side_effect = hold_card_edit
        publish = asyncio.create_task(view.dispatch("clear", clearing))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            stale = await self.click(old_remove)
            self.assert_private_reply(stale)
            stale.edit_original_response.assert_not_awaited()
        finally:
            release.set()
            await publish

        self.assertIn("Состав: 0/100", self.public_card_text())

    async def test_planned_draft_keeps_its_hourly_expiry_after_restart(self):
        now = datetime.now(UTC)
        event = self.store.create_planned_event(str(GUILD), str(ACTOR), "planned-event", str(CHANNEL),
                                               "Плановое МП", timestamp(now - timedelta(minutes=1)),
                                               8, now=now - timedelta(hours=1))
        interaction = self.interaction()
        group = self.bot.tree.get_command("мп", guild=discord.Object(id=GUILD))
        command = group.get_command("запись").get_command("отчёт")
        await command.callback(interaction, event["id"], str(self.kind["id"]))
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(view.timeout, 3600)
        self.assertIn("Черновик действует 1 час", self.public_card_text())
        self.store.db.execute("UPDATE report_drafts SET expires_at=? WHERE request_id=?",
                              (time() - 1, view.draft.request_id))
        await self.stop()
        await self.start()

        self.assertFalse(self.bot.events.views)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM report_drafts").fetchone()[0], 0)
        await self.click(view.discard.custom_id)
        self.assertIn("закрыта", self.public_card_text())
        self.report_channel.send.assert_not_awaited()

    async def test_visible_draft_responds_if_initial_publication_response_is_lost(self):
        interaction = self.interaction()

        async def apply_then_disconnect(**payload):
            await self.edit(store_view=False, **payload)
            raise OSError("Discord applied the initial edit but lost the response")

        interaction.edit_original_response.side_effect = apply_then_disconnect
        with self.assertRaises(OSError):
            await self.invoke_draft(interaction)
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIn("Подтверждение отчёта", self.public_card_text())

        refresh = await self.click(view.refresh.custom_id)
        refresh.edit_original_response.assert_awaited_once()
        await self.click(view.discard.custom_id)
        self.assertIn("Черновик отменён", self.public_card_text())
        self.report_channel.send.assert_not_awaited()

    async def test_loading_draft_is_rendered_after_restart(self):
        interaction = self.interaction()
        self.message.flags.loading = True
        interaction.edit_original_response.side_effect = OSError("Discord did not apply the initial edit")
        with self.assertRaises(OSError):
            await self.invoke_draft(interaction)
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(self.message.components, [])
        await self.stop()
        await self.start()

        await self.bot.events.resume_publications(self.bot)
        self.message.fetch.assert_awaited_once()
        self.assertIn("Подтверждение отчёта", self.public_card_text())
        await self.click(view.discard.custom_id)
        self.assertIn("Черновик отменён", self.public_card_text())

    async def test_bulk_delete_closes_both_portal_cards_once_and_survives_restart(self):
        await self.create_draft()
        guild = str(GUILD)
        planned = self.store.create_planned_event(
            guild, str(ACTOR), "plan", str(CHANNEL), "Сбор", "2099-01-01T00:00:00.000Z", 5,
        )
        self.store.bind_planned_message(guild, planned["id"], str(MESSAGE + 1))
        portal = self.bot.portal_sync
        portal.channels = {str(CHANNEL)}
        portal.url, portal.token = "https://family.invalid/sync", "test-token"
        session = MagicMock()
        response = session.post.return_value.__aenter__.return_value
        response.status, response.json = 200, AsyncMock(return_value={"commands": []})

        async def exchange():
            await portal.exchange(session)
            return {item["id"]: item for item in session.post.call_args.kwargs["json"]["events"]}

        with patch.dict("os.environ", FAMILY_BOT_GUILD_ID=guild), patch("aiohttp.ClientSession"):
            portal.start()
            try:
                before = await exchange()
                self.assertEqual(set(before), {f"draft:{MESSAGE}", str(planned["id"])})
                self.assertFalse(any(row["closed"] for row in before.values()))
                payload = SimpleNamespace(guild_id=GUILD + 1, message_ids={MESSAGE, MESSAGE + 1})
                await self.bot.on_raw_bulk_message_delete(payload)
                self.assertEqual(await exchange(), {})
                payload.guild_id = GUILD
                await self.bot.on_raw_bulk_message_delete(payload)
                after = await exchange()
                self.assertEqual(set(after), set(before))
                for key, row in after.items():
                    self.assertTrue(row["closed"])
                    self.assertGreater(row["revision"], before[key]["revision"])
                await self.bot.on_raw_bulk_message_delete(payload)
                self.assertEqual(await exchange(), {})
            finally:
                await portal.close()
        await self.stop()
        await self.start()
        self.assertEqual(self.store.open_report_drafts(guild), [])
        self.assertTrue(self.store.planned_event(guild, planned["id"])["closed"])

    async def test_deleted_card_does_not_reopen_on_portal_after_restart(self):
        await self.create_draft()
        await self.stop()
        self.message.fetch.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                                                         "Unknown Message")
        await self.start()
        portal = self.bot.portal_sync
        portal.channels = {str(CHANNEL)}
        self.assertEqual(portal.draft_snapshots(), [])

        await self.bot.events.resume_publications(self.bot)
        self.message.fetch.assert_awaited_once()
        self.assertEqual(portal.draft_snapshots(), [])
        self.assertFalse(self.bot.events.views)
        await self.stop()
        await self.start()
        self.assertFalse(self.bot.events.views)
