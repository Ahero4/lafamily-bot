import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.commands import EventCommands
from lafamily.modules.events.payouts import allocate_bank

G='111111111111111111'
A='222222222222222222'
B='333333333333333333'


class AllocationTests(unittest.TestCase):
    def test_proportional_and_entire_bank(self):
        rows=allocate_bank(100,[{'user_id':A,'points':1},{'user_id':B,'points':2}])
        self.assertEqual({r['user_id']:r['amount'] for r in rows},{A:33,B:67})
        self.assertEqual(sum(r['amount'] for r in rows),100)

    def test_tie_is_stable_small_bank_and_zero_points(self):
        rows=[{'user_id':B,'points':1},{'user_id':A,'points':1},{'user_id':'4','points':0}]
        result=allocate_bank(1,rows)
        self.assertEqual([(r['user_id'],r['amount']) for r in result],[(A,1),(B,0)])
        self.assertEqual(result,allocate_bank(1,list(reversed(rows))))
        self.assertNotIn('amount',rows[0])

    def test_invalid_and_empty(self):
        for bank in (0,-1,True,1.5,1000000001):
            with self.assertRaises(UserError):allocate_bank(bank,[{'user_id':A,'points':1}])
        for rows in ([],[{'user_id':A,'points':0}]):
            with self.assertRaises(UserError):allocate_bank(100,rows)

    def test_large_integer_precision(self):
        rows=[{'user_id':str(i+1),'points':10**15+i} for i in range(101)]
        self.assertEqual(sum(r['amount'] for r in allocate_bank(1000000000,rows)),1000000000)


class PayoutCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_slash_reuses_ranked_flow_and_passes_week_and_thresholds(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        group = EventCommands(SimpleNamespace(store=store))
        interaction = object()
        for week, supplied, expected in (
            (-1, {}, {"rank6_min_mp": None, "rank6_min_points": None}),
            (0, {"rank6_min_mp": 16, "rank6_min_points": 250}, {"rank6_min_mp": 16, "rank6_min_points": 250}),
        ):
            with self.subTest(week=week):
                with patch("lafamily.modules.events.commands.open_ranked_payout", new_callable=AsyncMock) as open_payout:
                    await group.payout.callback(group, interaction, 100, week, **supplied)
                open_payout.assert_awaited_once_with(interaction, store, 100, week, **expected)
