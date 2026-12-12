import unittest
import re
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from lafamily.storage.database import Store
from lafamily.modules.prices.parser import Price, parse_prices
from lafamily.modules.prices.notifications import bonus_price_text, notify_maximum_prices

EXAMPLE=Path(__file__).resolve().parents[2].joinpath('fixtures').joinpath('prices_example.txt').read_text(encoding='utf-8-sig')

class NotificationBonusTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_modes_include_source_bonus_without_changing_repeat_protection(self):
        store=Store(':memory:'); self.addCleanup(store.close)
        store.replace_price_subscriptions('1','123',['Медь'],{'Медь':'max'})
        store.replace_price_subscriptions('1','456',['Медь'],{'Медь':'near'})
        report=parse_prices(EXAMPLE.replace('- Медь: $36 ($43)','- Медь: $60 ($72)'))
        message=SimpleNamespace(id=100,guild=SimpleNamespace(id=1),channel=SimpleNamespace(id=2,send=AsyncMock()))
        dm_ids=count(1000)
        dm=SimpleNamespace(send=AsyncMock(side_effect=lambda **kwargs:SimpleNamespace(
            id=next(dm_ids),author=SimpleNamespace(id=789),channel=SimpleNamespace(id=50))))
        message.guild.get_member=lambda user_id: dm
        message.guild.fetch_member=AsyncMock(return_value=dm)
        message.channel.permissions_for=lambda member:SimpleNamespace(view_channel=True)
        await notify_maximum_prices(store,message,report)
        self.assertEqual(dm.send.await_count,2)
        for call in dm.send.call_args_list:
            self.assertTrue(call.kwargs['content'].startswith('**Горщик**\n'))
            self.assertIn('**Медь: $60 ($72)** | макс. цена: $60 ($72) — ',call.kwargs['content'])
            self.assertNotIn('+20%',call.kwargs['content'])
            self.assertIn('Скупщик: **№',call.kwargs['content'])
        message.id=101
        await notify_maximum_prices(store,message,report)
        self.assertEqual(dm.send.await_count,2)

    async def test_direct_alerts_in_public_order_with_mixed_thresholds(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        # В базе первым оказался продукт; порядок доставки определяет публичная карточка.
        store.set_price_subscription('1', '123', 'Капуста', True)
        store.replace_price_subscriptions('1', '123', ['Капуста', 'Шкура'],
                                          {'Капуста':'near', 'Шкура':'max'})
        report = parse_prices(EXAMPLE)
        report.buyers[1]['Шкура'] = Price('Шкура', 1100, 1320)
        report.products['Капуста'] = Price('Капуста', 748, None)
        send = AsyncMock()
        guild = SimpleNamespace(id=1, fetch_member=AsyncMock(return_value=SimpleNamespace(send=send)))
        message = SimpleNamespace(id=100, guild=guild, channel=SimpleNamespace(id=2,
            permissions_for=lambda member: SimpleNamespace(view_channel=True)))
        await notify_maximum_prices(store, message, report)
        contents = [call.kwargs['content'] for call in send.await_args_list]
        self.assertEqual([content.splitlines()[0] for content in contents], ['**Охота**', '**Скупщик продуктов**'])
        self.assertIn('достигнут справочный максимум', contents[0])
        self.assertIn('95–100%', contents[1])

    def test_source_rounding_not_recalculated(self):
        report=parse_prices(EXAMPLE.replace('- Алмаз: $2903 ($3483)','- Алмаз: $3997 ($4796)'))
        self.assertEqual(bonus_price_text(report,'Алмаз',3997),' ($4796)')

    def test_tied_buyers_keep_their_own_bonuses(self):
        report=parse_prices(EXAMPLE.replace('- Медь: $36 ($43)','- Медь: $60 ($72)').replace('- Медь: $23 ($27)','- Медь: $60 ($71)'))
        text=bonus_price_text(report,'Медь',60)
        self.assertIn('№1: $72',text)
        self.assertIn('№2: $71',text)

    def test_products_have_no_bonus_price(self):
        report=parse_prices(EXAMPLE)
        for item, row in report.products.items():
            with self.subTest(item=item):
                self.assertEqual(bonus_price_text(report,item,row.base),'')

    def test_missing_material_bonus_is_not_calculated(self):
        report=parse_prices(re.sub(r' \(\$\d+\)', '', EXAMPLE))
        self.assertEqual(bonus_price_text(report,'Медь',36),'')
