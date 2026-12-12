"""Настройки, расписания и устойчивость периодических задач без реального Discord."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import discord

from lafamily.errors import UserError
from tests.test_behavior_lifecycle import ACTOR, CHANNEL, CLIENT, GUILD, MESSAGE, BotCase, interaction

G, U, C = map(str, (GUILD, ACTOR, CHANNEL))
ROLE = 666666666666666666


class AnnouncementCommands(BotCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.owner = interaction(admin=True)
        self.owner.id = MESSAGE
        self.role = SimpleNamespace(
            id=ROLE, is_default=lambda: False, guild=self.owner.guild, mentionable=True)
        self.owner.guild.get_role = lambda role_id: self.role if role_id == ROLE else None

    async def test_storage_changes_only_with_admin_consent_and_upload_permission(self):
        channel = self.owner.channel
        with self.assertRaisesRegex(UserError, "администратору"):
            await self.invoke("анонс настройки", interaction(), channel)
        permissions = channel.permissions_for.return_value
        permissions.attach_files = False
        with self.assertRaisesRegex(UserError, "прикреплять"):
            await self.invoke("анонс настройки", self.owner, channel)
        self.assertIsNone(self.store.announcement_storage(G))
        permissions.attach_files = True
        await self.invoke("анонс настройки", self.owner, channel)
        self.assertEqual(self.store.announcement_storage(G)["channel_id"], C)
        self.assertIsNone(self.store.announcement_storage(str(GUILD + 1)))
        self.assertIn("сохранено", self.owner.edit_original_response.await_args.kwargs["content"])

    async def test_private_templates_are_filtered_by_server_privilege_and_substring(self):
        template = self.store.save_announcement_template(G, "Капт", C, str(ROLE), "Сбор")
        self.store.save_announcement_template(G, "Рыбалка", C, str(ROLE), "На пирсе")
        self.store.save_announcement_template(str(GUILD + 1), "Капт 2", C, str(ROLE), "Чужая семья")
        for command in ("анонс разово", "анонс расписание"):
            for admin in (False, True):
                with self.subTest(command=command, admin=admin):
                    event = interaction(admin=admin)
                    event.response.autocomplete = AsyncMock()
                    await self.command(command)._invoke_autocomplete(
                        event, "шаблон", SimpleNamespace(шаблон="кАп"))
                    choices = event.response.autocomplete.await_args.args[0]
                    self.assertEqual([(c.name, c.value) for c in choices],
                                     [("Капт", str(template))] if admin else [])

    async def test_description_editor_rechecks_rights_before_changing_preview(self):
        await self.invoke("анонс оповещение", self.owner, "Общий сбор", "19:00", self.role)
        card = self.owner.edit_original_response.await_args.kwargs["view"]
        self.addCleanup(card.stop)
        initial = card.preview().description
        await card.description.callback(self.owner)
        editor = self.owner.response.send_modal.await_args.args[0]
        self.addCleanup(editor.stop)
        revoked = interaction(admin=False)
        with self.assertRaisesRegex(UserError, "администратору") as problem:
            await editor.on_submit(revoked)
        revoked.response.is_done.return_value = True
        await editor.on_error(revoked, problem.exception)
        revoked.followup.send.assert_awaited_once_with(str(problem.exception), ephemeral=True)
        revoked.edit_original_response.assert_not_awaited()
        self.assertEqual(card.preview().description, initial)
        self.assertEqual(self.store.recurring_notices(G, False), [])

    async def test_poll_sends_exactly_once_at_start_of_fifteen_minute_window(self):
        template = self.store.save_announcement_template(G, "Сбор", C, str(ROLE), "Холл")
        start = "2026-03-01T21:05:00.000Z"
        schedule = self.store.create_announcement_schedule(G, template, "once", start, None, None)
        channel = self.owner.channel
        channel.send.return_value = SimpleNamespace(id=MESSAGE)
        self.bot.fetch_channel = AsyncMock(return_value=channel)
        self.bot.is_ready = Mock(return_value=True)
        with patch("lafamily.modules.announcements.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 3, 1, 20, 49, 59, tzinfo=UTC)
            await self.bot.announcements.poll()
            channel.send.assert_not_awaited()
            clock.now.return_value += timedelta(seconds=1)
            await self.bot.announcements.poll()
            await self.bot.announcements.poll()
        channel.send.assert_awaited_once()
        message = channel.send.await_args.kwargs
        self.assertEqual(message["content"], f"<@&{ROLE}>")
        self.assertEqual(message["allowed_mentions"].to_dict()["roles"], [ROLE])
        self.assertEqual(message["embed"].description, "Холл")
        self.assertIsNotNone(message["view"])
        self.assertEqual(self.store.announcement_attempt(schedule, start)["state"], "sent")

    async def test_failed_automatic_backup_is_retried_after_six_hours_not_on_each_tick(self):
        self.bot.fetch_channel = AsyncMock(side_effect=OSError("private transport"))
        with patch("lafamily.storage.backup_store.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 3, 1, 22, 30, tzinfo=UTC)
            self.store.configure_database_backups(G, U, C)
            with self.assertLogs("lafamily.errors", level="ERROR") as record:
                await self.bot.backups.poll()
            self.assertNotIn("private transport", str(record.output))
            state = self.store.database_backup_settings(G)
            self.assertEqual(state["state"], "failed")
            self.assertIsNone(state["last_success_at"])
            self.assertEqual(state["next_at"], "2026-03-02T04:30:00.000Z")
            clock.now.return_value += timedelta(hours=5, minutes=59, seconds=59)
            await self.bot.backups.poll()
            self.bot.fetch_channel.assert_awaited_once_with(CHANNEL)
            clock.now.return_value += timedelta(seconds=1)
            with self.assertLogs("lafamily.errors", level="ERROR"):
                await self.bot.backups.poll()
            self.assertEqual(self.bot.fetch_channel.await_count, 2)


class PortalDeliveryTests(BotCase):
    async def test_raffle_page_binds_buttons_to_listed_prizes_only(self):
        portal = self.bot.raffles
        rows = [dict(id=f"draw-{n}", title=f"Приз {n}") for n in range(1, 8)]
        portal.request = AsyncMock(return_value={"raffles": rows})
        event = interaction()
        event.client = self.bot
        await self.invoke("розыгрыши", event, 2)
        portal.request.assert_awaited_once_with("list")
        result = event.edit_original_response.await_args.kwargs
        self.addCleanup(result["view"].stop)
        self.assertIn("Страница 2 из 2", result["embed"].footer.text)
        self.assertEqual(result["embed"].description, "**1.** Приз 6\n**2.** Приз 7")
        self.assertEqual([b.custom_id for b in result["view"].children], ["lafraffle:draw-6", "lafraffle:draw-7"])
        self.assertEqual(result["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())

    async def test_raffle_poll_pauses_for_restore_and_caps_backoff_after_outages(self):
        portal = self.bot.raffles
        portal.request = AsyncMock(side_effect=[OSError("private network data")] * 4 + [{"announcement": None}])
        self.bot.is_ready = Mock(return_value=True)
        self.bot.backups.restoring = True
        delays = []

        async def pause(seconds):
            delays.append(seconds)
            if len(delays) == 1:
                portal.request.assert_not_awaited()
                self.bot.backups.restoring = False
            if len(delays) == 6:
                raise asyncio.CancelledError

        clock = SimpleNamespace(sleep=pause, timeout=asyncio.timeout)
        with (patch("lafamily.modules.raffle_announcements.asyncio", clock),
              self.assertLogs("lafamily.modules.raffle_announcements", level="WARNING") as logs,
              self.assertRaises(asyncio.CancelledError)):
            await self.bot.raffle_announcements.run()
        self.assertEqual(delays, [15, 30, 60, 120, 120, 15])
        self.assertEqual(portal.request.await_args_list, [call("announcement-next")] * 5)
        self.assertNotIn("private network data", str(logs.output))

    async def test_join_poll_waits_for_ready_retries_and_advances_after_reporting_a_missing_user(self):
        claim = datetime.now(UTC).isoformat()
        application = dict(id="join-42", discord="@Candidate", discordId=None,
                           gameNick="Candidate_Player", gameId="42", claimId=claim, createdAt=claim)
        service = self.bot.join_verification
        service.portal.request = AsyncMock(side_effect=[
            TimeoutError("private query"), {"application": application}, {"ok": True}, {"application": None},
        ])
        self.bot.is_ready = Mock(side_effect=[False, True, True, True])
        guild = SimpleNamespace(query_members=AsyncMock(return_value=[]), fetch_member=AsyncMock())
        self.bot.get_guild = Mock(return_value=guild)
        delays = []

        async def pause(seconds):
            delays.append(seconds)
            if len(delays) == 1:
                service.portal.request.assert_not_awaited()
            if len(delays) == 4:
                raise asyncio.CancelledError

        clock = SimpleNamespace(sleep=pause, timeout=asyncio.timeout)
        with (patch("lafamily.modules.join_verification.asyncio", clock),
              patch.object(type(self.bot), "user", SimpleNamespace(id=CLIENT)),
              self.assertLogs("lafamily.modules.join_verification", level="WARNING") as logs,
              self.assertRaises(asyncio.CancelledError)):
            await service.run()
        self.assertEqual(delays, [5, 10, 1, 5])
        self.assertNotIn("private query", str(logs.output))
        guild.query_members.assert_awaited_once_with("candidate", limit=100, cache=False)
        guild.fetch_member.assert_not_awaited()
        self.assertEqual(service.portal.request.await_args_list, [
            call("claim"), call("claim"),
            call("delivery", applicationId="join-42", claimId=claim, status="not_found"), call("claim"),
        ])
