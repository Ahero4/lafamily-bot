"""Проверки публичных команд ведомостей со снимком начислений в SQLite."""
import csv

import discord

from lafamily.errors import UserError
from lafamily.modules.events.models import Draft
from tests.test_behavior_lifecycle import ACTOR, CHANNEL, GUILD, BotCase, interaction

G, U, C = map(str, (GUILD, ACTOR, CHANNEL))
PERIOD = ("2026-03-01T21:00:00.000Z", "2026-03-08T21:00:00.000Z")


class PayoutCommands(BotCase):
    def prepare(self):
        kind = self.store.set_type(G, U, "Капт", 10)
        for members in ([U, str(ACTOR + 1)], [U]):
            self.store.create_report(Draft(G, U, C, kind["id"], "Капт", 10, PERIOD[0], members=members))
        return self.store.create_payout_sheet(G, U, "fixture", PERIOD, 101)["id"]

    async def test_saved_statement_preserves_rounding_and_moscow_period_in_private_preview_and_csv(self):
        number = self.prepare()
        event = interaction(admin=True)
        await self.invoke("баллы ведомости посмотреть", event, number)
        event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = event.edit_original_response.await_args.kwargs
        self.assertIn("02.03.2026 00:00 — 09.03.2026 00:00 МСК", result["content"])
        self.assertIn("Банк: $101; участников: 2", result["content"])
        self.assertIn(f"<@{U}> — 20 балл. → $67", result["content"])
        self.assertIn(f"<@{ACTOR + 1}> — 10 балл. → $34", result["content"])
        self.assertEqual(result["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        attachment, = result["attachments"]
        self.assertEqual(attachment.filename, f"premii-{number}.csv")
        self.assertEqual(list(csv.reader(attachment.fp.read().decode("utf-8-sig").splitlines(), delimiter=";")), [
            ["Ведомость", "Статус", "Период с", "Период до", "Участник", "Баллы", "Сумма"],
            [str(number), "Подготовлена", *PERIOD, U, "20", "67"],
            [str(number), "Подготовлена", *PERIOD, str(ACTOR + 1), "10", "34"],
        ])
        event.channel.send.assert_not_awaited()

    async def test_cancelled_statement_is_not_a_payment_instruction(self):
        number = self.prepare()
        self.store.transition_payout(G, U, number, "cancelled")
        event = interaction(admin=True)
        await self.invoke("баллы ведомости посмотреть", event, number)
        result = event.edit_original_response.await_args.kwargs
        self.assertIn("Отменена", result["content"])
        self.assertNotIn("<@", result["content"])
        self.assertNotIn("→", result["content"])
        self.assertEqual(self.store.payout_sheet(G, number)["state"], "cancelled")

    async def test_unapproved_or_unauthorized_statement_cannot_be_posted_to_public_channel(self):
        number = self.prepare()
        for admin, refusal in [(False, "администратору"), (True, "после утверждения")]:
            event = interaction(admin=admin)
            event.client = self.bot
            with self.assertRaisesRegex(UserError, refusal):
                await self.invoke("баллы ведомости опубликовать", event, number)
            event.channel.send.assert_not_awaited()
            event.edit_original_response.assert_not_awaited()
        self.assertEqual(self.store.payout_sheet(G, number)["state"], "prepared")

    async def test_payout_destination_requires_admin_ascii_id_and_history_permission(self):
        event = interaction(admin=True)
        command = "баллы ведомости канал"
        for value in ("１２３４５６７８９０１２３４５６７８", "123", f"<#{C}>"):
            with self.assertRaisesRegex(UserError, "числовой ID"):
                await self.invoke(command, event, value)
        event.guild.fetch_channel.assert_not_awaited()
        with self.assertRaisesRegex(UserError, "администратору"):
            await self.invoke(command, interaction(), C)
        permissions = event.channel.permissions_for.return_value
        permissions.read_message_history = False
        with self.assertRaisesRegex(UserError, "чтение истории"):
            await self.invoke(command, event, C)
        self.assertIsNone(self.store.payout_notice_channel(G))
        permissions.read_message_history = True
        await self.invoke(command, event, C)
        self.assertEqual(self.store.payout_notice_channel(G), C)
        self.assertIsNone(self.store.payout_notice_channel(str(GUILD + 1)))
        self.assertIn(f"<#{C}>", event.edit_original_response.await_args.kwargs["content"])
