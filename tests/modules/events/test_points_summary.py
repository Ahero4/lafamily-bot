"""Администраторская сводка и недельный рейтинг участников."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.commands import EventCommands, StatisticsCommands
from lafamily.modules.events.models import Draft
from lafamily.modules.events.service import EventService
from lafamily.modules.events.time import week_range

GUILD = "111111111111111111"
ACTOR = "222222222222222222"
MEMBER = "333333333333333333"
OTHER = "444444444444444444"
PERIOD = week_range(now=datetime(2026, 10, 25, 10, tzinfo=UTC))


def setup_store():
    store = Store(":memory:")
    store.configure(GUILD, ACTOR, "555555555555555555", "organizer", "manager")
    store.set_type(GUILD, ACTOR, "МП", 10)
    kind = store.types(GUILD)[0]
    draft = Draft(GUILD, ACTOR, "555555555555555555", kind["id"], kind["name"], 10,
                  "2026-10-18T10:00:00.000Z", members=[MEMBER, OTHER])
    return store, draft


class SummaryStorageTests(unittest.TestCase):
    def setUp(self):
        self.store, self.draft = setup_store()
        self.addCleanup(self.store.close)

    def test_old_participants_are_included_with_zero_week_points(self):
        self.store.create_report(self.draft)
        self.store.create_report(replace(self.draft, request_id="this-week", occurred_at=PERIOD[0], points=7, members=[MEMBER]))
        rows = self.store.points_summary(GUILD, PERIOD)
        self.assertEqual(rows, [
            {"user_id": MEMBER, "total_points": 17, "week_points": 7},
            {"user_id": OTHER, "total_points": 10, "week_points": 0},
        ])

    def test_cancellation_and_guild_isolation_apply_to_both_totals(self):
        self.store.create_report(self.draft)
        current = self.store.create_report(replace(self.draft, request_id="current", occurred_at=PERIOD[0], points=7, members=[MEMBER]))
        self.store.cancel_report(GUILD, ACTOR, current["id"], "Ошибка")
        rows = self.store.points_summary(GUILD, PERIOD)
        self.assertTrue(all(row["total_points"] == 10 and row["week_points"] == 0 for row in rows))
        self.assertEqual(self.store.points_summary("999999999999999999", PERIOD), [])

    def test_week_start_included_and_end_excluded_from_week_column(self):
        for index, occurred in enumerate(("2026-10-18T20:59:59.999Z", PERIOD[0], "2026-10-25T20:59:59.999Z", PERIOD[1])):
            self.store.create_report(replace(self.draft, request_id=f"boundary-{index}", occurred_at=occurred, members=[MEMBER]))
        self.assertEqual(self.store.points_summary(GUILD, PERIOD), [
            {"user_id": MEMBER, "total_points": 40, "week_points": 20},
        ])

    def test_pages_are_stable_with_tied_points(self):
        members = [str(600000000000000000 + index) for index in range(25)]
        self.store.create_report(replace(self.draft, members=members))
        first = self.store.points_summary(GUILD, PERIOD, limit=20)
        second = self.store.points_summary(GUILD, PERIOD, limit=20, offset=20)
        self.assertEqual([row["user_id"] for row in first + second], members)
        self.assertEqual(len(first), 20)
        self.assertEqual(len(second), 5)


class SummaryCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store, self.draft = setup_store()
        self.addCleanup(self.store.close)
        self.service = EventService(self.store)
        self.addCleanup(self.service.close)
        self.group = EventCommands(self.service)

    def interaction(self, admin=False, role=None):
        return SimpleNamespace(
            guild_id=int(GUILD), guild=SimpleNamespace(), permissions=discord.Permissions(administrator=admin),
            user=SimpleNamespace(roles=[SimpleNamespace(id=role)] if role else []),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()), edit_original_response=AsyncMock(),
        )

    async def execute(self, interaction, page=1):
        with patch("lafamily.modules.events.commands.week_range", return_value=PERIOD):
            await self.group.points_statistics.callback(self.group, interaction, page)

    async def test_non_admin_roles_are_denied_before_sending_statistics(self):
        for role in (None, "organizer", "manager"):
            interaction = self.interaction(role=role)
            with self.subTest(role=role), self.assertRaises(UserError):
                await self.execute(interaction)
            interaction.response.send_message.assert_not_awaited()

    async def test_admin_gets_both_columns_privately_without_pings(self):
        self.store.create_report(self.draft)
        self.store.create_report(replace(self.draft, request_id="this-week", occurred_at=PERIOD[0], points=7, members=[MEMBER]))
        interaction = self.interaction(admin=True)
        await self.execute(interaction)
        payload = interaction.edit_original_response.call_args.kwargs
        self.assertTrue(interaction.response.defer.call_args.kwargs["ephemeral"])
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
        self.assertIn(f"<@{MEMBER}> — всего **17**, неделя **7**", payload["embed"].description)
        self.assertIn(f"<@{OTHER}> — всего **10**, неделя **0**", payload["embed"].description)

    async def test_empty_result_and_next_page_hint(self):
        interaction = self.interaction(admin=True)
        await self.execute(interaction)
        self.assertIn("пока нет", interaction.edit_original_response.call_args.kwargs["embed"].description)
        self.store.create_report(replace(self.draft, members=[str(600000000000000000 + index) for index in range(21)]))
        await self.execute(interaction)
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assertIn("страница:2", embed.footer.text)
        self.assertEqual(embed.description.count("<@"), 20)
        await self.execute(interaction, page=2)
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assertEqual(embed.description.count("<@"), 1)
        self.assertNotIn("Дальше", embed.footer.text)
        await self.execute(interaction, page=3)
        self.assertIn("меньший номер", interaction.edit_original_response.call_args.kwargs["embed"].description)


class RankingCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store, self.draft = setup_store()
        self.addCleanup(self.store.close)
        self.service = EventService(self.store)
        self.addCleanup(self.service.close)
        self.group = StatisticsCommands(self.service)
        self.members = [str(10_000_000_000_000_000_000 + index) for index in range(41)]

    def interaction(self, user_id=int(ACTOR), guild_id=int(GUILD)):
        return SimpleNamespace(
            guild_id=guild_id, user=SimpleNamespace(id=user_id),
            response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock(),
        )

    async def execute(self, *, week=0, page=1):
        interaction = self.interaction()
        with patch("lafamily.modules.events.commands.week_range", return_value=PERIOD) as period:
            await self.group.ranking.callback(self.group, interaction, week=week, page=page)
        period.assert_called_once_with(week)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return interaction.edit_original_response.call_args.kwargs

    def add_members(self, count):
        self.store.create_report(replace(self.draft, occurred_at=PERIOD[0], members=self.members[:count]))

    async def test_personal_points_include_only_own_active_reports_in_requested_moscow_week(self):
        self.store.create_report(replace(
            self.draft, occurred_at="2026-10-18T21:00:00.000Z",
            outcome="win", win_bonus=3, mvp_id=MEMBER, mvp_bonus=4,
        ))
        self.store.create_report(replace(
            self.draft, occurred_at="2026-10-25T20:59:59.999Z", request_id="sunday",
        ))
        self.store.create_report(replace(
            self.draft, occurred_at="2026-10-25T21:00:00.000Z", request_id="new-week",
        ))
        cancelled = self.store.create_report(replace(
            self.draft, occurred_at="2026-10-23T12:00:00.000Z", request_id="cancelled",
        ))
        self.store.cancel_report(GUILD, ACTOR, cancelled["id"], "Ошибка")
        interaction = self.interaction(int(MEMBER))
        with patch("lafamily.modules.events.time.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 10, 26, 12, tzinfo=UTC)
            await self.group.personal.callback(self.group, interaction, week=-1)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = interaction.edit_original_response.await_args.kwargs
        self.assertIn("19.10.2026 00:00 — 26.10.2026 00:00", payload["content"])
        self.assertIn(f"<@{MEMBER}> — **27** очк., МП: 2", payload["content"])
        self.assertNotIn(OTHER, payload["content"])
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})

    async def test_rankings_show_forty_then_move_forward_and_back_in_the_chosen_week(self):
        self.add_members(41)
        self.store.create_report(replace(self.draft, request_id="outside-period", occurred_at=PERIOD[1]))
        first = await self.execute(week=-1)
        embed, view = first["embed"], first["view"]
        self.assertEqual(first["allowed_mentions"].to_dict(), {"parse": []})
        self.assertEqual(embed.title, "Рейтинг • страница 1")
        self.assertEqual(embed.description.count("<@"), 40)
        self.assertIn(f"40. <@{self.members[39]}>", embed.description)
        self.assertNotIn(self.members[40], embed.description)
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.next_page.disabled)

        forward = self.interaction()
        self.assertTrue(await view.interaction_check(forward))
        await view.next_page.callback(forward)
        forward.response.defer.assert_awaited_once_with()
        second = forward.edit_original_response.call_args.kwargs
        self.assertIs(second["view"], view)
        self.assertEqual(second["embed"].title, "Рейтинг • страница 2")
        self.assertIn(f"41. <@{self.members[40]}>", second["embed"].description)
        self.assertEqual(second["embed"].description.count("<@"), 1)
        self.assertFalse(view.previous.disabled)
        self.assertTrue(view.next_page.disabled)

        backward = self.interaction()
        await view.previous.callback(backward)
        self.assertEqual(backward.edit_original_response.call_args.kwargs["embed"].description, embed.description)
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.next_page.disabled)

        await view.on_timeout()
        backward.edit_original_response.assert_awaited_with(view=view)
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_exactly_forty_and_empty_period_disable_navigation(self):
        empty = await self.execute()
        self.assertIn("Начислений за этот период нет.", empty["embed"].description)
        self.assertTrue(all(button.disabled for button in empty["view"].children))
        self.add_members(40)
        full = await self.execute()
        self.assertEqual(full["embed"].description.count("<@"), 40)
        self.assertTrue(all(button.disabled for button in full["view"].children))

    async def test_direct_page_and_fallback_when_page_does_not_exist(self):
        self.add_members(41)
        second = await self.execute(page=2)
        self.assertIn(f"41. <@{self.members[40]}>", second["embed"].description)
        self.assertFalse(second["view"].previous.disabled)
        fallback = await self.execute(page=10_000)
        self.assertEqual(fallback["embed"].title, "Рейтинг • страница 1")
        self.assertIn("На странице 10000 нет участников", fallback["embed"].footer.text)
        self.assertFalse(fallback["view"].next_page.disabled)

    async def test_full_embed_with_long_discord_ids_and_sqlite_integers_fits(self):
        largest_count = 2**63 - 1
        smallest_points = -(2**63)
        rows = [{"user_id": member, "points": smallest_points, "events": largest_count} for member in self.members]
        with patch.object(self.store, "statistics", return_value=rows):
            result = await self.execute(page=10_000)
        embed = result["embed"]
        self.assertEqual(embed.description.count("<@"), 40)
        self.assertIn(f"400000. <@{self.members[39]}>", embed.description)
        self.assertLessEqual(len(embed.description), 4096)
        self.assertLessEqual(len(embed), 6000)

    async def test_foreign_user_and_guild_cannot_turn_pages(self):
        self.add_members(41)
        view = (await self.execute())["view"]
        for interaction in (self.interaction(user_id=int(OTHER)), self.interaction(guild_id=int(OTHER))):
            with self.assertRaises(UserError):
                await view.interaction_check(interaction)
            interaction.edit_original_response.assert_not_awaited()

    async def test_failed_edit_can_be_retried_from_same_page(self):
        self.add_members(41)
        view = (await self.execute())["view"]
        failed = self.interaction()
        failed.edit_original_response.side_effect = OSError("test")
        with self.assertRaises(OSError):
            await view.next_page.callback(failed)
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.next_page.disabled)

        # Если Discord успел показать страницу 2, пользователь видит только кнопку «Назад».
        stale_back = self.interaction()
        await view.previous.callback(stale_back)
        self.assertEqual(stale_back.edit_original_response.call_args.kwargs["embed"].title,
                         "Рейтинг • страница 1")
        self.assertFalse(view.next_page.disabled)

        retry = self.interaction()
        await view.next_page.callback(retry)
        self.assertEqual(retry.edit_original_response.call_args.kwargs["embed"].title, "Рейтинг • страница 2")
