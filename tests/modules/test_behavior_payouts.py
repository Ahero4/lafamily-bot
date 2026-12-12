"""Ведомости — страницы, отправка ровно одному игроку и повтор после отключения бота."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from lafamily.modules.events.models import Draft
from lafamily.modules.events.ranked_payouts import (
    PayoutPublicationUpdates, publish_ranked_payout, ranked_admin_view,
)
from tests.modules.test_behavior_discord import DiscordCase, GUILD, OWNER, CHANNEL, SECOND, THIRD


PERIOD = ("2026-01-05T00:00:00Z", "2026-01-12T00:00:00Z")


class PayoutButtonsTests(DiscordCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = SimpleNamespace(user=self.guild.me, config=SimpleNamespace(guild_id=int(GUILD)),
                                      store=self.store, backups=SimpleNamespace(restoring=False),
                                      is_ready=lambda: True)
        self.guild.get_member = lambda uid: SimpleNamespace(id=uid, display_name=f"Player-{uid}")
        self.messages = []

        async def send(content, *, embed=None, embeds=None, **options):
            message = SimpleNamespace(id=500 + len(self.messages), author=self.client.user, channel=self.channel,
                                      embeds=embeds or [embed], components=[], edit=AsyncMock(), content=content)
            self.messages.append(message)
            return message

        async def history(limit, after=None):
            for message in reversed(self.messages):
                if not after or message.id > after.id:
                    yield message

        self.channel.send = AsyncMock(side_effect=send)
        self.channel.history = history

    def admin(self):
        request = self.interaction(admin=True)
        request.client = self.client
        return request

    def prepare(self, players):
        kind = self.store.set_type(GUILD, OWNER, "Заезд", 10)
        self.store.create_report(Draft(GUILD, OWNER, CHANNEL, kind["id"], "Заезд", 10,
                                       PERIOD[0], members=players))
        return self.store.create_ranked_payout(GUILD, OWNER, "first", PERIOD, 100, CHANNEL)

    def approved(self):
        sheet = self.prepare([SECOND, THIRD])
        for player, rank in ((SECOND, "6"), (THIRD, "5")):
            sheet = self.store.edit_ranked_payout(GUILD, OWNER, sheet["id"], sheet["revision"], player, rank)
        return self.store.transition_payout(GUILD, OWNER, sheet["id"], "approved", sheet["revision"])

    @staticmethod
    def players(view):
        return [option.value for option in view.children[0].options]

    async def test_twenty_first_player_has_a_separate_page_and_invalid_bank_does_not_change_sheet(self):
        recipients = [str(600000000000000000 + index) for index in range(21)]
        sheet = self.prepare(recipients)
        first = (await ranked_admin_view(self.admin(), self.store, sheet))["view"]
        self.assertTrue(self.button(first, "Назад").disabled)
        self.assertEqual(len(self.players(first)), 20)
        forward = self.admin()
        await self.button(first, "Далее").callback(forward)
        second = forward.edit_original_response.await_args.kwargs["view"]
        self.assertTrue(self.button(second, "Далее").disabled)
        self.assertEqual(len(self.players(second)), 1)
        self.assertCountEqual(self.players(first) + self.players(second), recipients)
        old = self.admin()
        old.data = {"values": [self.players(first)[0]]}
        picker = second.children[0]
        await self.private_error(second, old, picker, picker.callback(old), "текущей странице")
        backward = self.admin()
        await self.button(second, "Назад").callback(backward)
        back = backward.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(self.players(back), self.players(first))
        opening = self.admin()
        await self.button(back, "Изменить банк").callback(opening)
        modal = opening.response.send_modal.await_args.args[0]
        modal.bank._value = "99.9"
        invalid = self.admin()
        await self.private_error(modal, invalid, None, modal.on_submit(invalid), "целым числом")
        self.assertEqual(self.store.payout_sheet(GUILD, sheet["id"]), sheet)

    async def test_repeat_notification_opens_same_receipt_and_pings_only_selected_player(self):
        sheet = self.approved()
        self.store.set_payout_notice_channel(GUILD, OWNER, CHANNEL)
        view = (await ranked_admin_view(self.admin(), self.store, sheet))["view"]
        selection = self.admin()
        selection.data = {"values": [SECOND]}
        await view.children[0].callback(selection)
        selected = selection.edit_original_response.await_args.kwargs["view"]
        notify = self.button(selected, "Уведомить о выплате")
        revoked = self.admin()
        revoked.permissions.administrator = False
        await self.private_error(selected, revoked, notify, notify.callback(revoked), "администратору")
        self.channel.send.assert_not_awaited()

        sent = self.admin()
        await notify.callback(sent)
        message, = self.messages
        self.assertEqual(message.content, f"<@{SECOND}>")
        self.assertIn("$60", message.embeds[0].description)
        self.assertEqual(self.channel.send.await_args.kwargs["allowed_mentions"].to_dict(),
                         {"parse": [], "users": [int(SECOND)]})
        message.components = list(message.edit.await_args.kwargs["view"].children)
        self.channel.fetch_message = AsyncMock(return_value=message)
        reminder = sent.edit_original_response.await_args.kwargs
        self.assertIn(f"https://discord.com/channels/{GUILD}/{CHANNEL}/500", reminder["embeds"][0].description)
        again = self.admin()
        await self.button(reminder["view"], "Показать уведомление").callback(again)
        self.channel.fetch_message.assert_awaited_once_with(500)
        self.channel.send.assert_awaited_once()
        receipts = self.store.payout_notices(GUILD, sheet["id"])
        self.assertEqual([(r["user_id"], r["message_id"]) for r in receipts], [(SECOND, "500")])
        self.assertIsNone(receipts[0]["acknowledged_at"])

    async def test_background_refresh_after_recovery_updates_existing_post_without_republishing(self):
        sheet = self.approved()
        await publish_ranked_payout(self.admin(), self.store, sheet["id"])
        message, = self.messages
        self.assertNotIn("Выплачена", message.content)
        self.store.transition_payout(GUILD, OWNER, sheet["id"], "paid")
        edited = asyncio.Event()
        message.edit.side_effect = lambda **kwargs: edited.set()
        partial = SimpleNamespace(fetch=AsyncMock(return_value=message))
        public = SimpleNamespace(get_partial_message=Mock(return_value=partial))
        self.client.get_partial_messageable = Mock(return_value=public)
        updates = PayoutPublicationUpdates(self.client)
        self.addAsyncCleanup(updates.close)
        self.client.backups.restoring = True
        updates.start()
        await asyncio.sleep(0)
        await updates.close()
        self.client.get_partial_messageable.assert_not_called()
        self.assertTrue(self.store.pending_payout_post_renders(GUILD, time.time()))

        self.client.backups.restoring = False
        updates.start()
        await asyncio.wait_for(edited.wait(), 2)
        await updates.close()
        self.client.get_partial_messageable.assert_called_once_with(int(CHANNEL), guild_id=int(GUILD))
        public.get_partial_message.assert_called_once_with(message.id)
        self.assertIn("Выплачена", message.edit.await_args.kwargs["content"])
        self.assertEqual(message.edit.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertEqual(self.store.pending_payout_post_renders(GUILD, time.time()), [])
        self.channel.send.assert_awaited_once()
