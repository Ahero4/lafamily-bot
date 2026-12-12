import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import ANY, AsyncMock, Mock, patch

import discord

from lafamily.portal.control_admin import dispatch
from lafamily.portal.control_common import ControlContext
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.prices.service import PriceService

G, U, C, R, S, M = (str(100000000000000000 + i) for i in range(6))


class AdminControlTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(':memory:')
        self.addCleanup(self.db.close)
        self.client = NS(store=self.db, backups=NS(restoring=False),
                         events=NS(update_report_card=AsyncMock(return_value=True)),
                         prices=Mock(process=AsyncMock(return_value='published')))
        self.channel = ch = Mock(spec=discord.TextChannel)
        ch.id, ch.name = int(C), 'отчёты'
        ch.send = AsyncMock(return_value=NS(id=int(M)))
        ch.fetch_message = AsyncMock(return_value=NS(id=int(M)))
        ch.permissions_for.return_value = discord.Permissions.all()
        self.guild = ch.guild = NS(id=int(G), me=NS(), get_channel=lambda i: ch if i == ch.id else None, fetch_channel=AsyncMock(return_value=ch),
                                   fetch_roles=AsyncMock(return_value=[NS(id=int(i), is_default=lambda: False)
                                                                       for i in (S, R)]),
                                   fetch_member=AsyncMock(return_value=NS(id=int(U), bot=False)))
        self.member = NS(id=int(U), guild=self.guild)

    async def send(self, section, action='read', level='admin', **params):
        ctx = ControlContext(self.client, self.guild, self.member, level, G, U)
        return await dispatch(ctx, dict(id='7975e920-cc96-40d8-a7f5-559ee7ed56bc',
                                        section=section, action=action, params=params))

    async def test_roles_are_current_and_admin_only(self):
        args = dict(channel=C, organizers=R + ', ' + S, managers=S)
        with self.assertRaises(UserError):
            await self.send('settings', 'configure', 'manager', **args)
        with self.assertRaises(UserError):
            await self.send('settings', 'configure', **dict(args, organizers=G))
        self.assertIsNone(self.db.settings(G))
        await self.send('settings', 'configure', **args)
        self.assertEqual(self.db.settings(G)['organizer_role_ids'], [R, S])
        self.assertEqual((await self.send('settings'))['panel']['forms'][0]['fields'][0]['value'], C)

    async def test_barn_credit_once_and_cancel_by_manager(self):
        with self.assertRaises(UserError):
            await self.send('barn', 'reward', 'manager', points='90')
        await self.send('barn', 'reward', points='90')
        args = dict(channel=C, member=U, amount='+157к')
        for _ in range(2):
            await self.send('barn', 'collect', 'organizer', **args)
        self.channel.send.assert_awaited_once()
        reward, history = self.db.control_barn(G)
        self.assertEqual((reward, len(history), history[0]['amount'], history[0]['points']), (90, 1, 157000, 90))
        self.assertEqual(self.db.control_barn(R), (None, []))
        cancel = dict(report=str(history[0]['id']), reason='ошибка')
        with self.assertRaises(UserError):
            await self.send('barn', 'cancel', 'organizer', **cancel)
        await self.send('barn', 'cancel', 'manager', **cancel)
        self.assertTrue(self.db.control_barn(G)[1][0]['cancelled_at'])
        self.client.events.update_report_card.assert_awaited_once()

    async def test_barn_rejects_bots_and_hidden_channel(self):
        await self.send('barn', 'reward', points='0')
        args = dict(channel=C, member=U, amount='52')
        self.guild.fetch_member.return_value.bot = True
        with self.assertRaises(UserError):
            await self.send('barn', 'collect', **args)
        self.guild.fetch_member.return_value.bot = False
        self.channel.permissions_for.return_value = discord.Permissions.none()
        with self.assertRaises(UserError):
            await self.send('barn', 'collect', **args)
        self.assertEqual(self.db.control_barn(G), (0, []))

    async def test_saved_without_card_is_explained(self):
        await self.send('barn', 'reward', points='55')
        self.channel.send.side_effect = TimeoutError()
        result = await self.send('barn', 'collect', channel=C, member=U, amount='12')
        self.assertIn('не повторяйте', result['message'].lower())
        self.assertEqual(len(self.db.control_barn(G)[1]), 1)

    async def test_prices_channel_separation_and_no_dm_on_reprocessing(self):
        with self.assertRaises(UserError):
            await self.send('prices', level='organizer')
        self.db.configure(G, U, C, R, S)
        with self.assertRaises(UserError):
            await self.send('prices', 'configure', 'manager', channel=C)
        self.db.configure(G, U, S, R, S)
        await self.send('prices', 'configure', 'manager', channel=C)
        self.assertIn('удаля', (await self.send('prices'))['panel']['forms'][0]['description'])
        await self.send('prices', 'process', 'manager', message=M)
        self.client.prices.process.assert_awaited_once_with(self.channel.fetch_message.return_value, notify=False, before_effect=ANY)
        self.channel.permissions_for.return_value = discord.Permissions.none()
        with self.assertRaises(UserError):
            await self.send('prices', 'process', 'manager', message=M)

    async def test_prices_access_revoked_while_waiting_for_processing(self):
        self.db.configure(G, U, S, M, R)
        self.db.configure_prices(G, U, C)
        self.member.bot = False
        self.member.guild_permissions = discord.Permissions.none()
        self.member.roles = [NS(id=int(R))]
        self.guild.fetch_member.return_value = self.member
        self.client.user = None
        self.client.intents = NS(message_content=True)
        self.client.get_guild = lambda key: self.guild
        self.client.is_ready = lambda: True
        self.channel.fetch_message.return_value = NS(id=int(M), channel=self.channel, guild=self.guild)
        service = self.client.prices = PriceService(self.client, self.db, int(G))
        ctx = ControlContext(self.client, self.guild, self.member, 'manager', G, U)
        cmd = dict(section='prices', action='process', params={'message': M}, actorDiscordId=U,
                   expiresAt=(datetime.now(UTC) + timedelta(minutes=1)).isoformat())
        with patch('lafamily.modules.prices.service.extract_prices') as parse:
            async with service.lock:
                task = asyncio.create_task(dispatch(ctx, cmd))
                await asyncio.sleep(0)
                self.channel.fetch_message.assert_awaited_once()
                self.assertFalse(task.done())
                self.member.roles = []
            with self.assertRaises(UserError):
                await task
            parse.assert_not_called()
        self.channel.send.assert_not_awaited()

    async def test_private_history_and_revoked_channel(self):
        self.db.configure(G, U, C, R, S)
        self.db.configure_barn(G, U, 10)
        visible = self.db.create_barn_collection(G, U, U, C, 'barn:1', 17)
        self.db.create_barn_collection(G, U, M, S, 'barn:2', 42)
        response = await self.send('barn', level='manager')
        self.assertEqual(len(response['panel']['rows']), 1)
        self.assertNotIn(M, str(response['panel']))
        self.channel.permissions_for.return_value.read_message_history = False
        response = await self.send('barn', level='manager')
        self.assertEqual(response['panel']['rows'], [])
        self.assertNotIn(C, str(response['panel']))
        with self.assertRaises(UserError):
            await self.send('barn', 'cancel', level='manager', report=str(visible['id']), reason='нет доступа')
        self.assertIsNone(self.db.report(G, visible['id'])['cancelled_at'])

    async def test_changed_rate_during_member_lookup_is_not_credited(self):
        self.db.configure_barn(G, U, 90)

        async def change_rate(key):
            self.db.configure_barn(G, U, 0)
            return NS(id=key, bot=False)

        self.guild.fetch_member.side_effect = change_rate
        with self.assertRaises(UserError):
            await self.send('barn', 'collect', channel=C, member=U, amount='10')
        self.assertEqual(self.db.control_barn(G), (0, []))
        self.channel.send.assert_not_awaited()

    async def test_changed_roles_and_price_channel_are_not_overwritten(self):
        async def change_settings(key):
            self.db.configure(G, U, S, M, R)
            self.db.configure_prices(G, U, R)
            return self.channel
        self.guild.fetch_channel.side_effect = change_settings
        with self.assertRaises(UserError):
            await self.send('settings', 'configure', channel=C, organizers=R, managers=S)
        self.assertEqual(self.db.settings(G)['channel_id'], S)
        self.db.configure_prices(G, U, M)
        with self.assertRaises(UserError):
            await self.send('prices', 'configure', channel=C)
        self.assertEqual(self.db.price_settings(G)['channel_id'], R)
