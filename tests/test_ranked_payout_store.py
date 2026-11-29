"""Расчёт с весами, миграция ведомостей и подтверждения получателей."""

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from lafamily.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft
from lafamily.modules.events.payout_calculation import ranked_payout_preview
from lafamily.modules.events.time import week_range

GUILD = "111111111111111111"
ADMIN = "222222222222222222"
FIRST = "333333333333333333"
SECOND = "444444444444444444"
THIRD = "555555555555555555"
CHANNEL = "666666666666666666"
NEW_CHANNEL = "777777777777777777"
MESSAGE = "888888888888888888"
NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)
PERIOD = week_range(now=NOW)
PREVIOUS = week_range(-1, NOW)


def player(user_id, rank, points=10, excluded=False):
    return dict(user_id=user_id, rank=rank, points=points, excluded=excluded)


class RankingCalculationTests(unittest.TestCase):
    def test_equal_combined_points_means_sixty_forty(self):
        rows = [player(FIRST, 6, 20), player(SECOND, 5), player(THIRD, 5)]
        result = ranked_payout_preview(100, rows)
        self.assertEqual([row["amount"] for row in result], [60, 20, 20])
        self.assertEqual([row["points"] for row in result], [20, 10, 10])
        self.assertNotIn("amount", rows[0])

    def test_one_rank_five_among_eight_equal_rank_six_players(self):
        rows = [player(str(300000000000000000 + index), 6) for index in range(8)]
        rank_five = player(SECOND, 5)
        amounts = [row["amount"] for row in ranked_payout_preview(1300, rows + [rank_five])]
        self.assertEqual(amounts, [150] * 8 + [100])

    def test_single_rank_exclusions_unassigned_and_stable_rounding(self):
        rows = [
            player(SECOND, 5), player(FIRST, 5), player(THIRD, 6, 999_999, excluded=True),
            player(ADMIN, None, 99_999),
        ]
        self.assertEqual([row["amount"] for row in ranked_payout_preview(3, rows)], [1, 2, None, None])
        self.assertEqual([row["amount"] for row in ranked_payout_preview(3, rows[2:])], [None, None])
        with self.assertRaises(UserError):
            ranked_payout_preview(0, rows)


class RankedPayoutStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name, "payouts.sqlite")
        self.store = Store(self.file)
        self.addCleanup(lambda: self.store.close())
        self.kind = self.store.set_type(GUILD, ADMIN, "МП", 10)

    def report(self, period=PERIOD, members=(FIRST, SECOND)):
        return self.store.create_report(Draft(
            guild_id=GUILD, organizer_id=ADMIN, channel_id=CHANNEL, type_id=self.kind["id"],
            type_name="МП", points=10, occurred_at=period[0], members=list(members),
        ))

    def draft(self, request="draft", period=PERIOD):
        return self.store.create_ranked_payout(GUILD, ADMIN, request, period, 100, CHANNEL)

    def edit(self, sheet, member, action):
        return self.store.edit_ranked_payout(GUILD, ADMIN, sheet["id"], sheet["revision"], member, action)

    def approve(self, sheet):
        return self.store.transition_payout(GUILD, ADMIN, sheet["id"], "approved", sheet["revision"])

    def test_snapshot_and_revision_guards(self):
        report = self.report()
        draft = self.draft()
        self.assertEqual(self.draft()["id"], draft["id"])
        bound = self.store.bind_payout_draft(GUILD, draft["id"], CHANNEL, MESSAGE)
        self.assertEqual(bound["draft_message_id"], MESSAGE)
        with self.assertRaises(UserError):
            self.store.bind_payout_draft(GUILD, draft["id"], NEW_CHANNEL, MESSAGE)
        with self.assertRaises(UserError):
            self.approve(draft)
        changed = self.edit(draft, FIRST, "6")
        with self.assertRaises(UserError):
            self.edit(draft, SECOND, "5")
        with self.assertRaises(UserError):
            self.approve(draft)

        self.store.cancel_report(GUILD, ADMIN, report["id"], "После снимка")
        sheet = self.approve(self.edit(changed, SECOND, "exclude"))
        self.assertEqual([row["points"] for row in sheet["rows"]], [10, 10])
        self.assertEqual([row["amount"] for row in sheet["rows"]], [100, None])
        with self.assertRaises(UserError):
            self.edit(sheet, SECOND, "restore")

    def test_previous_rank_inherited_but_exclusion_does_not_carry_over(self):
        self.report(PREVIOUS)
        previous = self.edit(self.draft("previous", PREVIOUS), FIRST, "6")
        self.approve(self.edit(previous, SECOND, "exclude"))
        self.report(members=(FIRST, SECOND, THIRD))
        sheet = self.draft()
        self.assertEqual([row["rank"] for row in sheet["rows"]], [6, None, None])
        self.assertTrue(all(not row["excluded"] for row in sheet["rows"]))

    def test_empty_and_duplicate_approvals_and_restore(self):
        self.report()
        empty = self.edit(self.edit(self.draft(), FIRST, "exclude"), SECOND, "exclude")
        with self.assertRaises(UserError):
            self.approve(empty)
        prepared = self.edit(self.edit(empty, FIRST, "6"), FIRST, "restore")
        self.assertFalse(prepared["rows"][0]["excluded"])
        self.store.bind_payout_draft(GUILD, prepared["id"], prepared["draft_channel_id"], "1")
        same_week = self.edit(self.edit(self.draft("other"), FIRST, "6"), SECOND, "exclude")
        self.approve(prepared)
        with self.assertRaises(UserError):
            self.approve(same_week)

    def test_cancellation_is_revision_guarded_archived_and_allows_new_draft(self):
        self.report()
        original = self.draft()
        changed = self.edit(original, FIRST, '6')
        number = changed['id']
        with self.assertRaises(UserError):
            self.store.transition_payout(GUILD, ADMIN, number, 'cancelled', original['revision'])

        cancelled = self.store.transition_payout(GUILD, ADMIN, number, 'cancelled', changed['revision'])
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertEqual(cancelled['revision'], changed['revision'] + 1)
        self.assertEqual(cancelled['rows'], changed['rows'])
        self.assertEqual(self.store.transition_payout(GUILD, ADMIN, number, 'cancelled', changed['revision']), cancelled)
        count = self.store.db.execute("SELECT COUNT(*) FROM audit_log WHERE action='payout.cancelled'").fetchone()[0]
        self.assertEqual(count, 1)
        with self.assertRaises(UserError):
            self.approve(cancelled)
        with self.assertRaises(UserError):
            self.store.claim_payout_notice(GUILD, number, FIRST, CHANNEL, None)

        fresh = self.draft('another')
        self.assertNotEqual(fresh['id'], number)
        self.assertEqual(fresh['state'], 'prepared')
        self.assertIsNone(fresh['rows'][0]['rank'])
        approved = self.approve(self.edit(self.edit(fresh, FIRST, '6'), SECOND, '5'))
        with self.assertRaisesRegex(UserError, 'только черновик'):
            self.store.transition_payout(GUILD, ADMIN, approved['id'], 'cancelled', approved['revision'])
        paid = self.store.transition_payout(GUILD, ADMIN, approved['id'], 'paid')
        with self.assertRaisesRegex(UserError, 'только черновик'):
            self.store.transition_payout(GUILD, ADMIN, paid['id'], 'cancelled', paid['revision'])

    def test_confirmation_survives_reopen_and_checks_all_coordinates(self):
        self.report()
        draft = self.edit(self.edit(self.draft(), FIRST, "6"), SECOND, "exclude")
        number = draft["id"]
        self.store.set_payout_notice_channel(GUILD, ADMIN, CHANNEL)
        with self.assertRaises(UserError):
            self.store.claim_payout_notice(GUILD, number, FIRST, CHANNEL, None)
        self.approve(draft)
        with self.assertRaises(UserError):
            self.store.claim_payout_notice(GUILD, number, SECOND, CHANNEL, None)
        boundary = "123456789012345678"
        pending = self.store.claim_payout_notice(GUILD, number, FIRST, CHANNEL, boundary)
        self.assertIsNone(pending["message_id"])
        self.store.set_payout_notice_channel(GUILD, ADMIN, NEW_CHANNEL)
        self.assertEqual(self.store.claim_payout_notice(GUILD, number, FIRST, NEW_CHANNEL, None), pending)
        self.store.bind_payout_notice(GUILD, number, FIRST, CHANNEL, MESSAGE)
        self.store.transition_payout(GUILD, ADMIN, number, "paid")
        self.store.close()
        self.store = Store(self.file)
        for guild, user, channel, message in (
            (GUILD, SECOND, CHANNEL, MESSAGE), ("other", FIRST, CHANNEL, MESSAGE),
            (GUILD, FIRST, NEW_CHANNEL, MESSAGE), (GUILD, FIRST, CHANNEL, boundary),
        ):
            with self.assertRaises(UserError):
                self.store.acknowledge_payout_notice(guild, number, user, channel, message)
        acknowledged = self.store.acknowledge_payout_notice(GUILD, number, FIRST, CHANNEL, MESSAGE)
        self.assertIsNotNone(acknowledged["acknowledged_at"])
        self.assertEqual(self.store.acknowledge_payout_notice(GUILD, number, FIRST, CHANNEL, MESSAGE), acknowledged)
        self.assertEqual(self.store.payout_notices(GUILD, number), [acknowledged])
        self.assertEqual(self.store.payout_notices("other", number), [])

    def test_old_sqlite_sheet_and_status_remain_readable(self):
        filename = self.file.with_name("legacy.sqlite")
        rows = [{"user_id": FIRST, "points": 10, "amount": 100, "remainder": 0}]
        with sqlite3.connect(filename) as connection:
            connection.execute("""
                CREATE TABLE payout_sheets (
                    id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                    actor_id TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL, bank INTEGER NOT NULL,
                    rows_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'prepared',
                    created_at TEXT NOT NULL, approved_at TEXT, paid_at TEXT
                )
            """)
            connection.execute("""
                INSERT INTO payout_sheets
                (guild_id, request_id, actor_id, start_at, end_at, bank, rows_json, created_at)
                VALUES (?, 'old', ?, ?, ?, 100, ?, ?)
            """, (GUILD, ADMIN, *PERIOD, json.dumps(rows), PERIOD[0]))
        connection.close()
        legacy = Store(filename)
        self.addCleanup(legacy.close)
        self.assertFalse(legacy.payout_sheet(GUILD, 1)["ranked"])
        self.assertEqual(legacy.transition_payout(GUILD, ADMIN, 1, "approved")["rows"], rows)
