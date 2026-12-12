import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft
from lafamily.modules.events.time import week_range


GUILD = '111111111111111111'
ADMIN = '222222222222222222'
FIRST = '333333333333333333'
SECOND = '444444444444444444'
THIRD = '555555555555555555'
CHANNEL = '666666666666666666'
NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)
CURRENT = week_range(now=NOW)
PREVIOUS = week_range(-1, NOW)


class PayoutRankSyncStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'rank-sync.sqlite'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.kind = self.store.set_type(GUILD, ADMIN, 'МП', 10)

    def _report(self, period, members):
        self.store.create_report(Draft(
            guild_id=GUILD, organizer_id=ADMIN, channel_id=CHANNEL, type_id=self.kind['id'],
            type_name='МП', points=10, occurred_at=period[0], members=list(members),
        ))

    def _ranked_approved(self, request, period, actions):
        self._report(period, (user for user, _ in actions))
        sheet = self.store.create_ranked_payout(GUILD, ADMIN, request, period, 1, CHANNEL)
        for user, action in actions:
            sheet = self.store.edit_ranked_payout(GUILD, ADMIN, sheet['id'], sheet['revision'], user, action)
        return self.store.transition_payout(GUILD, ADMIN, sheet['id'], 'approved', sheet['revision'])

    def test_first_paid_transition_keeps_zero_amount_included_and_is_idempotent(self):
        approved = self._ranked_approved('first', CURRENT, [(FIRST, '6'), (SECOND, '5'), (THIRD, 'exclude')])
        number = approved['id']
        self.assertEqual({row['user_id']: row['amount'] for row in approved['rows']},
                         {FIRST: 1, SECOND: 0, THIRD: None})
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, number), [])

        with patch.object(self.store, 'audit', side_effect=RuntimeError('audit failed')):
            with self.assertRaisesRegex(RuntimeError, 'audit failed'):
                self.store.transition_payout(GUILD, ADMIN, number, 'paid')
        self.assertEqual(self.store.payout_sheet(GUILD, number)['state'], 'approved')
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, number), [])

        paid = self.store.transition_payout(GUILD, ADMIN, number, 'paid')
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, number), [
            {'user_id': FIRST, 'rank': 6}, {'user_id': SECOND, 'rank': 5},
        ])
        with self.assertRaises(UserError):
            self.store.pending_payout_rank_sync('other', number)
        self.assertFalse(self.store.finish_payout_rank_sync('other', number, FIRST, 'applied'))
        self.assertTrue(self.store.finish_payout_rank_sync(GUILD, number, FIRST, 'applied'))
        self.assertFalse(self.store.finish_payout_rank_sync(GUILD, number, FIRST, 'skipped'))
        self.assertEqual(self.store.transition_payout(GUILD, ADMIN, number, 'paid'), paid)
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, number), [{'user_id': SECOND, 'rank': 5}])
        self.assertEqual(self.store.db.execute(
            "SELECT COUNT(*) FROM audit_log WHERE guild_id=? AND action='payout.paid'", (GUILD,)
        ).fetchone()[0], 1)

    def test_week_order_and_newer_paid_snapshot_without_jobs_supersede_only_included_members(self):
        # Более свежую неделю сохранили первой. Номер ведомости здесь не задаёт порядок.
        newer = self._ranked_approved('newer', CURRENT, [(FIRST, '5'), (SECOND, 'exclude')])
        older = self._ranked_approved('older', PREVIOUS, [(FIRST, '6'), (SECOND, '6')])
        self.assertLess(newer['id'], older['id'])
        self.store.transition_payout(GUILD, ADMIN, older['id'], 'paid')
        self.assertEqual(len(self.store.pending_payout_rank_sync(GUILD, older['id'])), 2)

        # Снимок уже выплаченной ведомости из версии до синхронизации ролей.
        self.store.db.execute("UPDATE payout_sheets SET state='paid' WHERE id=?", (newer['id'],))
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, newer['id']), [])
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, older['id']), [{'user_id': SECOND, 'rank': 6}])
        self.assertFalse(self.store.finish_payout_rank_sync(GUILD, older['id'], FIRST, 'applied'))
        self.assertTrue(self.store.finish_payout_rank_sync(GUILD, older['id'], SECOND, 'skipped'))

    def test_paid_sheets_before_migration_and_new_legacy_payments_do_not_enqueue(self):
        ranked = self._ranked_approved('before-migration', PREVIOUS, [(FIRST, '6')])
        self.store.transition_payout(GUILD, ADMIN, ranked['id'], 'paid')
        self.store.close()
        with closing(sqlite3.connect(self.path)) as database:
            database.execute('DROP TABLE payout_rank_sync')
        self.store = Store(self.path)
        self.store.transition_payout(GUILD, ADMIN, ranked['id'], 'paid')
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, ranked['id']), [])

        self._report(CURRENT, [SECOND])
        legacy = self.store.create_payout_sheet(GUILD, ADMIN, 'legacy', CURRENT, 10)
        self.store.transition_payout(GUILD, ADMIN, legacy['id'], 'approved')
        self.store.transition_payout(GUILD, ADMIN, legacy['id'], 'paid')
        self.assertEqual(self.store.pending_payout_rank_sync(GUILD, legacy['id']), [])
