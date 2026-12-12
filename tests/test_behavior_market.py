"""Подписка из меню, уведомления и исправление цен через редактирование сообщения."""
import csv
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import discord

from lafamily.errors import UserError
from lafamily.modules.prices.parser import parse_prices
from tests.test_behavior_lifecycle import ACTOR, CHANNEL, CLIENT, GUILD, MESSAGE, BotCase, interaction

G, U = str(GUILD), str(ACTOR)
REPORT = Path(__file__).with_name("fixtures").joinpath("prices_example.txt").read_text(encoding="utf-8-sig")


class MarketTests(BotCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store.configure_prices(G, U, str(CHANNEL))
        self.event = interaction()
        self.channel = self.event.channel
        self.source = SimpleNamespace(
            id=MESSAGE, guild=self.event.guild, channel=self.channel, author=self.event.user,
            content=REPORT, embeds=[], message_snapshots=[], delete=AsyncMock(),
        )

    async def menu(self):
        await self.invoke("скупщик подписки", self.event)
        self.event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        view = self.event.edit_original_response.await_args.kwargs["view"]
        self.addCleanup(view.stop)
        return view

    async def select(self, field, *values):
        # Discord заполняет только для чтения поле values перед вызовом callback.
        with patch.object(discord.ui.Select, "values", list(values)):
            await field.callback(self.event)

    async def test_threshold_applies_to_confirmed_items_only_after_owner_consent(self):
        self.store.set_price_subscription(G, U, "Медь", True)
        view = await self.menu()
        for stranger in (interaction(actor=ACTOR + 1), interaction(guild_id=GUILD + 1)):
            self.assertFalse(await view.interaction_check(stranger))
            refusal = stranger.response.send_message.await_args
            self.assertIn("другому участнику", refusal.args[0])
            self.assertTrue(refusal.kwargs["ephemeral"])
        self.assertTrue(await view.interaction_check(self.event))
        await self.select(view.selector, "Карп", "Медь")
        await self.select(view.mode_selector, "near")
        await self.select(view.scope_selector, "Медь")
        await self.select(view.mode_selector, "max")
        preview = self.event.response.edit_message.await_args.kwargs["content"]
        self.assertIn("**95 - 100**\nКарп", preview)
        self.assertIn("**Макс. цена**\nМедь", preview)
        self.assertEqual(self.store.price_subscription_modes(G, U), {"Медь": "max"})
        await view.confirm.callback(self.event)
        self.assertEqual(self.store.price_subscription_modes(G, U), {"Карп": "near", "Медь": "max"})
        self.assertIsNone(self.event.edit_original_response.await_args.kwargs["view"])
        self.assertFalse(await view.interaction_check(interaction()))

    async def test_revoked_channel_access_does_not_save_or_replace_the_selection(self):
        view = await self.menu()
        await self.select(view.selector, "Медь")
        self.channel.permissions_for.side_effect = lambda member: (
            discord.Permissions.none() if member.id == ACTOR else discord.Permissions.all())
        with self.assertRaisesRegex(UserError, "нет доступа") as failure:
            await view.confirm.callback(self.event)
        self.event.response.type = discord.InteractionResponseType.deferred_message_update
        self.event.response.is_done.return_value = True
        await view.on_error(self.event, failure.exception, view.confirm)
        self.event.followup.send.assert_awaited_once_with(str(failure.exception), ephemeral=True)
        self.assertEqual(self.store.price_subscriptions(G, U), [])
        self.assertEqual(self.event.edit_original_response.await_count, 1)
        self.assertTrue(await view.interaction_check(self.event))

    async def test_repeated_peak_notifies_only_the_subscriber_once_by_dm(self):
        self.store.set_price_subscription(G, U, "Медь", True)
        self.event.user.send.return_value = SimpleNamespace(
            id=MESSAGE + 9, channel=SimpleNamespace(id=777), author=SimpleNamespace(id=CLIENT))
        high = parse_prices(REPORT.replace("$36 ($43)", "$60 ($72)"))
        await self.bot.prices.notify_subscribers(self.source, high)
        self.source.id += 1
        await self.bot.prices.notify_subscribers(self.source, high)
        self.event.guild.fetch_member.assert_awaited_once_with(ACTOR)
        self.event.user.send.assert_awaited_once()
        sent = self.event.user.send.await_args.kwargs
        self.assertIn("Медь: $60 ($72)", sent["content"])
        self.assertNotIn("Карп", sent["content"])
        self.assertEqual(sent["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        self.channel.send.assert_not_awaited()

    async def test_source_edit_updates_one_publication_and_corrects_day_maximum_in_moscow(self):
        card = SimpleNamespace(id=MESSAGE + 1, edit=AsyncMock())
        self.channel.send.return_value = card
        self.channel.fetch_message.side_effect = {MESSAGE: self.source, card.id: card}.__getitem__
        self.bot.fetch_channel = AsyncMock(return_value=self.channel)
        notice = SimpleNamespace(guild_id=GUILD, channel_id=CHANNEL, message_id=MESSAGE)
        self.bot.backups.restoring = True
        await self.bot.on_raw_message_edit(notice)
        self.bot.backups.restoring = False
        for guild, channel in ((GUILD + 1, CHANNEL), (GUILD, CHANNEL + 1)):
            await self.bot.on_raw_message_edit(SimpleNamespace(guild_id=guild, channel_id=channel, message_id=MESSAGE))
        self.bot.fetch_channel.assert_not_awaited()

        # У второго объявления $36. Его корректировка со следующего дня остаётся в исходном дне.
        with patch("lafamily.storage.insights_store.timestamp", return_value="2026-07-12T20:59:59.000Z"):
            self.store.save_price_history(G, "900", "original", parse_prices(REPORT))
        with patch("lafamily.storage.insights_store.timestamp", return_value="2026-07-12T21:00:00.000Z"):
            await self.bot.on_raw_message_edit(notice)
        self.source.content = REPORT.replace("$36 ($43)", "$54 ($64)")
        with patch("lafamily.storage.insights_store.timestamp", return_value="2026-07-14T01:13:00.000Z"):
            await self.bot.on_raw_message_edit(notice)
            await self.bot.on_raw_message_edit(notice)
        self.channel.send.assert_awaited_once()
        card.edit.assert_awaited_once()
        self.source.delete.assert_not_awaited()

        history = self.command("скупщик история")
        self.event.response.autocomplete = AsyncMock()
        await history._invoke_autocomplete(self.event, "товар", SimpleNamespace(товар="МеД"))
        suggestions = self.event.response.autocomplete.await_args.args[0]
        self.assertIn(("Медь", "Медь"), [(s.name, s.value) for s in suggestions])
        self.assertTrue(all("мед" in s.name.casefold() for s in suggestions))
        with patch("lafamily.modules.insights.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 7, 14, 12, tzinfo=UTC)
            await self.invoke("скупщик история", self.event, "Медь", 3)
        reply = self.event.edit_original_response.await_args.kwargs
        self.assertIn("2026-07-13  ·  **$23–$54**", reply["content"])
        sheet, graph = reply["attachments"]
        self.assertEqual((sheet.filename, graph.filename), ("prices.csv", "prices.svg"))
        data = sheet.fp.read().decode("utf-8-sig").splitlines()
        self.assertEqual(list(csv.reader(data, delimiter=";"))[1:],
                         [["2026-07-12", "23", "36", "1"], ["2026-07-13", "23", "54", "1"]])
        svg = ElementTree.fromstring(graph.fp.read())
        self.assertIn("Медь", "".join(svg.itertext()))
        points = svg.find(".//{*}polyline").get("points").split()
        self.assertEqual(len(points), 2)
        first, second = [tuple(map(float, p.split(","))) for p in points]
        self.assertLess(first[0], second[0])
        self.assertGreater(first[1], second[1])  # В SVG более высокая цена имеет меньшую координату Y.
