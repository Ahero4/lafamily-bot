"""Расчёт с весами, миграция ведомостей и подтверждения получателей."""

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft, new_direct_report_request_id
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

    def report(self, period=PERIOD, members=(FIRST, SECOND), *, direct=False, occurred_at=None):
        draft = Draft(
            guild_id=GUILD, organizer_id=ADMIN, channel_id=CHANNEL, type_id=self.kind["id"],
            type_name="МП", points=10, occurred_at=occurred_at or period[0], members=list(members),
        )
        if direct:
            draft.request_id = new_direct_report_request_id()
        return self.store.create_report(draft)

    def draft(self, request="draft", period=PERIOD, **thresholds):
        return self.store.create_ranked_payout(GUILD, ADMIN, request, period, 100, CHANNEL, **thresholds)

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

    def test_change_bank_preserves_bound_draft_and_freezes_recalculated_amounts(self):
        self.report(members=(FIRST, SECOND, THIRD))
        sheet = self.edit(self.edit(self.edit(self.draft(), FIRST, "6"), SECOND, "5"), THIRD, "exclude")
        number = sheet["id"]
        sheet = self.store.bind_payout_draft(GUILD, number, CHANNEL, MESSAGE)

        for guild, revision, bank in (
            (GUILD, sheet["revision"] - 1, 250),
            (GUILD, sheet["revision"], 0),
            (GUILD, sheet["revision"], 1_000_000_001),
            ("other", sheet["revision"], 250),
        ):
            with self.subTest(guild=guild, revision=revision, bank=bank), self.assertRaises(UserError):
                self.store.change_ranked_payout_bank(guild, ADMIN, number, revision, bank)
        self.assertEqual(self.store.payout_sheet(GUILD, number), sheet)

        changed = self.store.change_ranked_payout_bank(GUILD, ADMIN, number, sheet["revision"], 250)
        self.assertEqual((changed["id"], changed["bank"], changed["state"]), (number, 250, "prepared"))
        self.assertEqual((changed["draft_channel_id"], changed["draft_message_id"]), (CHANNEL, MESSAGE))
        self.assertEqual(changed["revision"], sheet["revision"] + 1)
        self.assertEqual(changed["rows"], sheet["rows"])
        repeated = self.store.change_ranked_payout_bank(GUILD, ADMIN, number, changed["revision"], 250)
        self.assertEqual(repeated, changed)
        self.assertEqual(len(self.store.payout_sheets(GUILD)), 1)
        with self.assertRaises(UserError):
            self.approve(sheet)
        approved = self.approve(changed)
        self.assertEqual({row["user_id"]: row["amount"] for row in approved["rows"]},
                         {FIRST: 150, SECOND: 100, THIRD: None})

    def test_bank_cannot_change_after_approval(self):
        self.report()
        draft = self.edit(self.edit(self.draft(), FIRST, "6"), SECOND, "5")
        approved = self.approve(draft)
        with self.assertRaises(UserError):
            self.store.change_ranked_payout_bank(GUILD, ADMIN, approved["id"], approved["revision"], 150)
        self.assertEqual(self.store.payout_sheet(GUILD, approved["id"]), approved)
        paid = self.store.transition_payout(GUILD, ADMIN, approved["id"], "paid")
        with self.assertRaises(UserError):
            self.store.change_ranked_payout_bank(GUILD, ADMIN, paid["id"], paid["revision"], 150)
        self.assertEqual(self.store.payout_sheet(GUILD, paid["id"]), paid)

    def test_automatic_ranks_use_optional_minimums_and_weekly_mp_snapshot(self):
        active = self.report(direct=True)
        self.report(members=(FIRST,), direct=True)
        self.report(members=(SECOND, THIRD))
        self.report(members=(SECOND,))
        self.report(PREVIOUS, members=(SECOND,), direct=True)
        self.report(members=(SECOND,), direct=True, occurred_at=PERIOD[1])
        cancelled = self.report(members=(SECOND,), direct=True)
        self.store.cancel_report(GUILD, ADMIN, cancelled["id"], "Не состоялось")
        other_kind = self.store.set_type("other", ADMIN, "МП", 10)
        self.store.create_report(Draft(
            "other", ADMIN, CHANNEL, other_kind["id"], "МП", 10, PERIOD[0],
            members=[THIRD], request_id=new_direct_report_request_id(),
        ))
        self.store.configure_barn(GUILD, ADMIN, 7)
        with patch("lafamily.storage.barn_store.timestamp", return_value=PERIOD[0]):
            self.store.create_barn_collection(GUILD, ADMIN, FIRST, CHANNEL, "barn-report", 10000)

        cases = (
            ("mp", {"rank6_min_mp": 2}, {FIRST: 6, SECOND: 5, THIRD: 5}),
            ("points", {"rank6_min_points": 30}, {FIRST: 5, SECOND: 6, THIRD: 5}),
            ("both", {"rank6_min_mp": 2, "rank6_min_points": 30}, {FIRST: 5, SECOND: 5, THIRD: 5}),
            ("exact", {"rank6_min_mp": 2, "rank6_min_points": 27}, {FIRST: 6, SECOND: 5, THIRD: 5}),
        )
        for request, thresholds, ranks in cases:
            with self.subTest(request=request):
                sheet = self.draft(request, **thresholds)
                self.assertEqual({row["user_id"]: row["rank"] for row in sheet["rows"]}, ranks)
                self.assertEqual({row["user_id"]: (row["mp_count"], row["points"]) for row in sheet["rows"]},
                                 {FIRST: (2, 27), SECOND: (1, 30), THIRD: (0, 10)})

        manual = self.edit(sheet, SECOND, "6")
        self.store.cancel_report(GUILD, ADMIN, active["id"], "После создания ведомости")
        self.assertEqual(self.store.payout_sheet(GUILD, manual["id"])["rows"], manual["rows"])
        self.assertEqual(next(row for row in manual["rows"] if row["user_id"] == SECOND)["rank"], 6)

    def test_pending_creation_distinguishes_no_rule_zero_and_changed_thresholds(self):
        self.report()
        manual = self.draft("without-rule")
        self.assertTrue(all(row["rank"] is None for row in manual["rows"]))
        self.assertEqual(self.draft("without-rule-retry")["id"], manual["id"])
        by_mp = self.draft("zero-mp", rank6_min_mp=0)
        by_points = self.draft("zero-points", rank6_min_points=0)
        stricter = self.draft("positive-mp", rank6_min_mp=1)
        self.assertEqual(len({manual["id"], by_mp["id"], by_points["id"], stricter["id"]}), 4)
        self.assertEqual(self.draft("same-zero-mp", rank6_min_mp=0)["id"], by_mp["id"])
        self.assertEqual(self.draft("same-zero-points", rank6_min_points=0)["id"], by_points["id"])
        self.assertTrue(all(row["rank"] == 6 for row in by_mp["rows"] + by_points["rows"]))
        self.assertTrue(all(row["rank"] == 5 for row in stricter["rows"]))

        changed = self.store.change_ranked_payout_bank(GUILD, ADMIN, by_mp["id"], by_mp["revision"], 200)
        recovered = self.draft("original-request-retried-after-bank-change", rank6_min_mp=0)
        self.assertEqual(recovered, changed)
        self.assertEqual(recovered["bank"], 200)
        self.assertEqual(len(self.store.payout_sheets(GUILD)), 4)

    def test_legacy_mp_backfill_snapshots_only_prepared_rows(self):
        self.report(PREVIOUS, direct=True)
        historical = self.edit(self.edit(self.draft("historical", PREVIOUS), FIRST, "6"), SECOND, "5")
        approved = self.approve(historical)
        active = self.report(direct=True)
        draft = self.edit(self.edit(self.draft(), FIRST, "6"), SECOND, "exclude")
        for sheet in (draft, approved):
            rows = [{key: value for key, value in row.items() if key != "mp_count"} for row in sheet["rows"]]
            self.store.db.execute("UPDATE payout_sheets SET rows_json=? WHERE id=?",
                                  (json.dumps(rows), sheet["id"]))
        legacy_draft = self.store.payout_sheet(GUILD, draft["id"])
        legacy_approved = self.store.payout_sheet(GUILD, approved["id"])

        self.store.close()
        self.store = Store(self.file)
        backfilled = self.store.payout_sheet(GUILD, draft["id"])
        self.assertEqual(backfilled["rows"], [dict(row, mp_count=1) for row in legacy_draft["rows"]])
        self.assertEqual(backfilled["bank"], legacy_draft["bank"])
        self.assertEqual(self.store.payout_sheet(GUILD, approved["id"]), legacy_approved)

        self.store.cancel_report(GUILD, ADMIN, active["id"], "После миграции")
        self.store.close()
        self.store = Store(self.file)
        self.assertEqual(self.store.payout_sheet(GUILD, draft["id"]), backfilled)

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
