import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft
from lafamily.modules.events.payout_notices import PayoutNoticeButton, send_ranked_notice
from lafamily.modules.events.time import week_range


GUILD = '111111111111111111'
ADMIN = '222222222222222222'
PLAYER = '333333333333333333'
CHANNEL = '444444444444444444'
BOT = '555555555555555555'


class PayoutNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.store.set_type(GUILD, ADMIN, 'МП', 10)
        period = week_range()
        kind = self.store.types(GUILD)[0]
        self.store.create_report(Draft(GUILD, ADMIN, CHANNEL, kind['id'], kind['name'], 10,
                                       period[0], members=[PLAYER]))
        sheet = self.store.create_ranked_payout(GUILD, ADMIN, 'notice-test', period, 100, CHANNEL)
        self.number = sheet['id']
        sheet = self.store.edit_ranked_payout(GUILD, ADMIN, self.number, sheet['revision'], PLAYER, '6')
        self.store.transition_payout(GUILD, ADMIN, self.number, 'approved', revision=sheet['revision'])
        self.store.set_payout_notice_channel(GUILD, ADMIN, CHANNEL)
        self.messages = []
        self.lose_response = False
        self.player = SimpleNamespace(id=int(PLAYER))
        self.guild = SimpleNamespace(id=int(GUILD), get_member=Mock(return_value=self.player))
        self.channel = SimpleNamespace(
            id=int(CHANNEL), guild=self.guild, send=AsyncMock(side_effect=self._channel_send),
            history=self._channel_history, fetch_message=AsyncMock(side_effect=self._fetch_message),
            permissions_for=Mock(return_value=discord.Permissions(view_channel=True)),
        )
        self.client = SimpleNamespace(config=SimpleNamespace(guild_id=int(GUILD)),
                                      user=SimpleNamespace(id=int(BOT)), store=self.store)
        destination = patch('lafamily.modules.events.payout_notices.payout_notice_destination',
                            new=AsyncMock(return_value=self.channel))
        destination.start()
        self.addCleanup(destination.stop)

    def _interaction(self, user_id, *, admin=False, message=None, channel_id=CHANNEL):
        return SimpleNamespace(
            guild_id=int(GUILD), guild=self.guild, channel_id=int(channel_id), client=self.client,
            user=SimpleNamespace(id=int(user_id)), permissions=discord.Permissions(administrator=admin),
            message=message, edit_original_response=AsyncMock(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                     type=None, is_done=Mock(return_value=False)),
        )

    async def _channel_history(self, limit, after=None):
        messages = self.messages[-1:] if limit == 1 else self.messages
        for message in messages:
            if after is None or message.id > after.id:
                yield message

    async def _fetch_message(self, ident):
        return next(message for message in self.messages if message.id == ident)

    async def _channel_send(self, content, *, embed, channel=None, **kwargs):
        message = SimpleNamespace(id=100 + len(self.messages), author=self.client.user,
                                  embeds=[embed], components=[], channel=channel or self.channel)

        async def edit(*, view, embed=None, allowed_mentions=None):
            message.components = list(view.children) if view else []
            if embed is not None:
                message.embeds = [embed]

        message.edit = AsyncMock(side_effect=edit)
        self.messages.append(message)
        if self.lose_response:
            self.lose_response = False
            raise OSError('response lost after posting')
        return message

    async def test_recovers_existing_notice_after_response_is_lost(self):
        self.lose_response = True
        admin = self._interaction(ADMIN, admin=True)
        with self.assertRaisesRegex(UserError, 'не подтвердил'):
            await send_ranked_notice(admin, self.store, self.number, PLAYER)
        self.assertFalse(self.messages[0].components)
        notice = await send_ranked_notice(admin, self.store, self.number, PLAYER)
        self.assertEqual(notice['message_id'], str(self.messages[0].id))
        self.assertEqual(self.messages[0].components[0].item.style, discord.ButtonStyle.success)
        self.channel.send.assert_awaited_once()
        allowed = self.channel.send.await_args.kwargs['allowed_mentions'].to_dict()
        self.assertEqual(allowed, {'users': [int(PLAYER)], 'parse': []})

    async def test_only_recipient_can_confirm_exact_message_and_retry_is_idempotent(self):
        admin = self._interaction(ADMIN, admin=True)
        receipt = await send_ranked_notice(admin, self.store, self.number, PLAYER)
        message = self.messages[0]
        original = message.components[0]
        button = await PayoutNoticeButton.from_custom_id(None, original.item, original.template.fullmatch(original.custom_id))

        outsider = self._interaction(ADMIN, admin=True, message=message)
        await button.callback(outsider)
        outsider.response.send_message.assert_awaited_once()
        wrong_channel = self._interaction(PLAYER, message=message, channel_id=GUILD)
        await button.callback(wrong_channel)
        self.assertIsNone(self.store.get_payout_notice(GUILD, self.number, PLAYER)['acknowledged_at'])

        self.store.transition_payout(GUILD, ADMIN, self.number, 'paid')
        recipient = self._interaction(PLAYER, message=message)
        await button.callback(recipient)
        confirmed = self.store.get_payout_notice(GUILD, self.number, PLAYER)
        self.assertTrue(confirmed['acknowledged_at'])
        self.assertEqual(confirmed['message_id'], receipt['message_id'])
        self.assertFalse(message.components)
        self.assertIn('Ознакомление подтверждено', message.embeds[0].description)
        await button.callback(recipient)
        self.assertEqual(await send_ranked_notice(admin, self.store, self.number, PLAYER), confirmed)
        self.channel.send.assert_awaited_once()

    async def test_unsent_pending_notice_uses_new_destination(self):
        self.store.claim_payout_notice(GUILD, self.number, PLAYER, CHANNEL, '0')
        new_id = '666666666666666666'
        self.store.set_payout_notice_channel(GUILD, ADMIN, new_id)
        destination = SimpleNamespace(id=int(new_id), guild=self.guild, history=self._channel_history,
                                      permissions_for=self.channel.permissions_for)

        async def send(*args, **kwargs):
            return await self._channel_send(*args, channel=destination, **kwargs)

        destination.send = AsyncMock(side_effect=send)
        with patch('lafamily.modules.events.payout_notices.payout_notice_destination',
                   new=AsyncMock(side_effect=lambda interaction, channel_id:
                                 self.channel if channel_id == CHANNEL else destination)):
            notice = await send_ranked_notice(self._interaction(ADMIN, admin=True), self.store, self.number, PLAYER)
        self.assertEqual(notice['channel_id'], new_id)
        self.channel.send.assert_not_awaited()
        destination.send.assert_awaited_once()

    async def test_recovery_ignores_old_discord_message_after_snapshot_changes(self):
        self.lose_response = True
        admin = self._interaction(ADMIN, admin=True)
        with self.assertRaises(UserError):
            await send_ranked_notice(admin, self.store, self.number, PLAYER)
        # Моделируем восстановление БД до утверждения и повторное утверждение с другой суммой.
        sheet = self.store.payout_sheet(GUILD, self.number)
        sheet['rows'][0]['amount'] = 70
        self.store.db.execute('UPDATE payout_sheets SET rows_json=?, bank=70 WHERE id=?',
                              (json.dumps(sheet['rows']), self.number))
        notice = await send_ranked_notice(admin, self.store, self.number, PLAYER)
        self.assertEqual(notice['message_id'], str(self.messages[1].id))
        self.assertIn('$70', self.messages[1].embeds[0].description)
        self.assertFalse(self.messages[0].components)
