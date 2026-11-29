import tempfile
import unittest
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.components import _component_factory

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.database import Store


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

    async def edit(self, *, view=None, **kwargs):
        if view is not None:
            self.message.flags.loading = False
            self.message.components = [_component_factory(component) for component in view.to_components()]
            if not view.is_finished() and view.is_dispatchable():
                self.bot._connection.store_view(view, self.message.id)
        return self.message

    def interaction(self, *, roles=("organizer",), actor=ACTOR, custom_id=None):
        response = SimpleNamespace(type=None, defer=AsyncMock(), send_message=AsyncMock())
        response.is_done = lambda: response.defer.await_count > 0 or response.send_message.await_count > 0
        return SimpleNamespace(client=self.bot, guild=self.guild, guild_id=GUILD,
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

    async def click(self, custom_id, **kwargs):
        interaction = self.interaction(custom_id=custom_id, **kwargs)
        view_store = self.bot._connection._view_store
        tasks = []
        with patch.object(view_store, "add_task", side_effect=tasks.append):
            view_store.dispatch_view(discord.ComponentType.button.value, custom_id, interaction)
        for task in tasks:
            await task
        self.assertEqual(len(tasks), 1, "Кнопка карточки должна иметь один обработчик после перезапуска")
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
        self.assertIs(self.message.components, visible_components)
        await self.click(discard)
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

    async def test_expired_card_remains_discardable_after_restart(self):
        view = await self.create_draft()
        discard, confirm = view.discard.custom_id, view.confirm.custom_id
        await self.stop()

        with patch("lafamily.database.time", return_value=time() + 3601):
            await self.start()
        self.assertFalse(self.bot.events.views)
        self.assert_private_reply(await self.click(confirm))
        await self.click(discard)
        self.assertIn("закрыта", self.public_card_text())
        self.report_channel.send.assert_not_awaited()

    async def test_visible_draft_responds_if_initial_publication_response_is_lost(self):
        interaction = self.interaction()

        async def apply_then_disconnect(**payload):
            await self.edit(**payload)
            raise OSError("Discord applied the initial edit but lost the response")

        interaction.edit_original_response.side_effect = apply_then_disconnect
        with self.assertRaises(OSError):
            await self.invoke_draft(interaction)
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIn("Подтверждение отчёта", self.public_card_text())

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
