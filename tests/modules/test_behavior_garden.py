"""Пользовательские команды личного сада. Один часовой пояс, без переходов в реальном времени."""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import discord

from tests.modules.test_behavior_discord import DiscordCase, GUILD, OWNER, SECOND


class GardenTests(DiscordCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)
        self.bot.garden.clock = lambda: self.now
        clock = self.enterContext(patch("lafamily.storage.garden_store.datetime"))
        clock.now.side_effect = lambda zone: self.now.astimezone(zone)

    async def card(self):
        request = self.interaction()
        await self.command("сад").callback(request)
        request.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return request.edit_original_response.await_args.kwargs

    @staticmethod
    def picker(view):
        return next(item for item in view.children if isinstance(item, discord.ui.Select))

    async def select_batch(self, view, label):
        picker = self.picker(view)
        option = next(x for x in picker.options if label in x.label)
        picker._values = [option.value]
        choosing = self.interaction()
        await picker.callback(choosing)
        changed = choosing.edit_original_response.await_args.kwargs["view"]
        self.assertEqual([x.value for x in self.picker(changed).options if x.default], [option.value])
        return changed

    async def test_care_is_scoped_to_selection_and_only_ripe_plants_are_collected(self):
        empty = await self.card()
        self.assertIn("Свободны все 9", empty["embed"].description)
        request = self.interaction()
        await self.button(empty["view"], "Посадить").callback(request)
        self.assertTrue(request.response.send_message.await_args.kwargs["ephemeral"])
        cultures = request.response.send_message.await_args.kwargs["view"]
        picker = self.picker(cultures)
        picker._values = [next(x.value for x in picker.options if x.label == "Капуста")]
        opening = self.interaction()
        await picker.callback(opening)
        modal = opening.response.send_modal.await_args.args[0]
        modal.quantity._value = "3"
        modal.remaining._value = "1"
        await modal.on_submit(self.interaction())
        self.store.garden_plant(GUILD, OWNER, "two", {"pineapple": 2}, self.now, remaining={"pineapple": 4})

        card = await self.card()
        self.assertIn("Занято 5/9", card["embed"].footer.text)
        selected = await self.select_batch(card["view"], "Капуста")
        care = self.interaction()
        await self.button(selected, "Обработал в этом часу").callback(care)
        cared = care.edit_original_response.await_args.kwargs
        self.assertEqual(cared["embed"].description.count("обработано в этом часу"), 1)
        feeding = self.interaction()
        await self.button(cared["view"], "Удобрил").callback(feeding)
        first, second = self.store.garden_snapshot(GUILD, OWNER, self.now)
        self.assertEqual((first["crop"], first["quantity"], first["progress"], first["fertilized"]),
                         ("cabbage", 3, 3, True))
        self.assertEqual((second["processed_hour"], second["fertilized"]), (None, False))

        self.now += timedelta(hours=1)
        grown = await self.card()
        self.assertEqual(grown["embed"].description.count("Созрело"), 1)
        all_plants = await self.select_batch(grown["view"], "Весь сад")
        collecting = self.interaction()
        await self.button(all_plants, "Собрать").callback(collecting)
        result = collecting.edit_original_response.await_args.kwargs["embed"]
        self.assertIn("Занято 2/9", result.footer.text)
        self.assertNotIn("Капуста", result.description)
        self.assertIn("Ананасы ×2", result.description)
        self.assertIn("осталось 4", result.description)

    async def test_foreign_or_invalid_edits_leave_crop_unchanged_and_errors_private(self):
        self.store.garden_plant(GUILD, OWNER, "one", {"pumpkin": 1}, self.now)
        before = self.store.garden_snapshot(GUILD, OWNER, self.now)
        garden = (await self.card())["view"]
        foreign = self.interaction(SECOND)
        await self.private_error(garden, foreign, garden.collect, garden.interaction_check(foreign), "владельцу")
        request = self.interaction()
        await garden.plant.callback(request)
        cultures = request.response.send_message.await_args.kwargs["view"]
        picker = self.picker(cultures)
        picker._values = ["cabbage"]
        guest = self.interaction(SECOND)
        await self.private_error(cultures, guest, picker, picker.callback(guest), "владельцу")
        guest.response.send_modal.assert_not_awaited()
        opening = self.interaction()
        await picker.callback(opening)
        modal = opening.response.send_modal.await_args.args[0]
        modal.quantity._value = "10"
        invalid = self.interaction()
        await self.private_error(modal, invalid, None, modal.on_submit(invalid), "от 1 до 9")
        chosen = await self.select_batch(garden, "Тыква")
        edit = self.interaction()
        await chosen.correct.callback(edit)
        correct = edit.response.send_modal.await_args.args[0]
        correct.remaining._value = "-1"
        stale = self.interaction()
        await self.private_error(correct, stale, None, correct.on_submit(stale), "целое число")
        self.assertEqual(self.store.garden_snapshot(GUILD, OWNER, self.now), before)
        self.assertEqual(self.store.garden_snapshot(GUILD, SECOND, self.now), [])
