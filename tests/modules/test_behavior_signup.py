"""Меню, регистрация и доступ к составу через публичные команды Discord."""
import csv
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from lafamily.errors import UserError
from tests.modules.test_behavior_discord import (
    DiscordCase, GUILD, OWNER, CHANNEL, ORGANIZER, MANAGER, SECOND, THIRD,
)


class EventMenuCase(DiscordCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store.configure(GUILD, OWNER, CHANNEL, ORGANIZER, MANAGER)

    async def events(self, *roles, admin=False):
        request = self.interaction(OWNER, *roles, admin=admin)
        await self.bot.menu.show_events(request)
        return request.edit_original_response.await_args.kwargs["view"]

    async def form(self, view, label, *roles, admin=False):
        opening = self.interaction(OWNER, *roles, admin=admin)
        self.assertTrue(await view.interaction_check(opening))
        await self.button(view, label).callback(opening)
        return opening.response.send_modal.await_args.args[0]

    def submit(self, *roles, admin=False):
        submission = self.interaction(OWNER, *roles, admin=admin)
        submission.type = discord.InteractionType.modal_submit
        return submission


class EventSignupTests(EventMenuCase):
    async def signup(self):
        view = await self.events(ORGANIZER)
        signup = await self.form(view, "Открыть запись", ORGANIZER)
        signup.fields["name"].component._value = "  Заезд "
        signup.fields["start"].component._value = "2099-01-02 12:00"
        signup.fields["capacity"].component._value = "1"
        signup.fields["reminder"].component._values = ["no"]
        message = SimpleNamespace(id=8181, jump_url="https://discord.invalid/8181",
                                  author=self.guild.me, edit=AsyncMock())
        self.channel.send = AsyncMock(return_value=message)
        await signup.on_submit(self.submit(ORGANIZER))
        card = self.channel.send.await_args.kwargs
        message.embeds = [card["embed"]]
        event = self.store.planned_by_message(GUILD, "8181")
        self.assertEqual((event["name"], event["capacity"], event["reminder_state"]), ("Заезд", 1, None))
        self.assertTrue(event["starts_at"].startswith("2099-01-02T09:00:00"))
        return card["view"], message, event["id"]

    def click(self, message, user):
        request = self.interaction(user)
        request.message = message
        request.client = SimpleNamespace(user=self.guild.me)
        return request

    async def test_reserve_promotion_and_csv_follow_actual_button_choices(self):
        signup, message, number = await self.signup()
        for user, label, response in (
            (OWNER, "Участвую", "основном составе"),
            (SECOND, "Участвую", "резерве"),
            (THIRD, "Возможно", "Возможно"),
        ):
            request = self.click(message, user)
            await self.button(signup, label).callback(request)
            request.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertIn(response, request.edit_original_response.await_args.kwargs["content"])
        self.assertIn("записано: 1; резерв: 1; возможно: 1", message.edit.await_args.kwargs["embed"].description)
        report = await self.form(await self.events(), "Состав записи")
        report.fields["number"].component._value = str(number)
        viewer = self.submit()
        await report.on_submit(viewer)
        payload = viewer.edit_original_response.await_args.kwargs
        roster, = payload["attachments"]
        with StringIO(roster.fp.read().decode("utf-8-sig")) as source:
            self.assertEqual(list(csv.reader(source, delimiter=";")), [
                ["Группа", "Участник"], ["Основной состав", OWNER], ["Резерв", SECOND], ["Возможно", THIRD],
            ])
        self.assertFalse(payload["allowed_mentions"].users)
        leave = self.click(message, OWNER)
        await self.button(signup, "Отказаться").callback(leave)
        self.assertIn("отказались", leave.edit_original_response.await_args.kwargs["content"])
        self.assertIn("записано: 1; резерв: 0; возможно: 1", message.edit.await_args.kwargs["embed"].description)
        event = self.store.planned_event(GUILD, number)
        self.assertEqual((event["going"], event["reserve"], event["maybe"]), ([SECOND], [], [THIRD]))
        self.assertEqual(self.store.points_history(GUILD, SECOND, 0, 10), [])

    async def test_lost_channel_access_blocks_registration_and_csv(self):
        signup, message, number = await self.signup()
        self.channel.permissions_for.return_value = discord.Permissions.none()
        joining = self.click(message, SECOND)
        await self.private_error(signup, joining, signup.going, signup.going.callback(joining), "Нет доступа")
        message.edit.assert_not_awaited()
        self.assertEqual(self.store.planned_event(GUILD, number)["going"], [])
        viewer = self.interaction(SECOND)
        with self.assertRaisesRegex(UserError, "Нет доступа"):
            await self.command("мп запись состав").callback(viewer, number)
        viewer.edit_original_response.assert_not_awaited()

    async def test_personal_menu_and_invalid_capacity_cannot_publish(self):
        view = await self.events(ORGANIZER)
        stranger = self.interaction(SECOND, ORGANIZER)
        await self.private_error(view, stranger, self.button(view, "Открыть запись"),
                                 view.interaction_check(stranger), "собственное меню")
        modal = await self.form(view, "Открыть запись", ORGANIZER)
        modal.fields["name"].component._value = "Заезд"
        modal.fields["start"].component._value = "2099-01-02 12:00"
        modal.fields["capacity"].component._value = "101"
        invalid = self.submit(ORGANIZER)
        await self.private_error(modal, invalid, None, modal.on_submit(invalid), "от 1 до 100")
        self.channel.send.assert_not_called()

    async def test_rates_and_autocomplete_hide_disabled_and_other_guild_events(self):
        self.store.set_type(GUILD, OWNER, "Капт", 10, 3, 5)
        self.store.set_type(GUILD, OWNER, "Гонки", 7)
        retired = self.store.set_type(GUILD, OWNER, "Капт старый", 1)
        self.store.disable_type(GUILD, OWNER, retired["id"])
        self.store.set_type("999", OWNER, "Капт чужой", 99)
        view = await self.events()
        opening = self.interaction()
        await self.button(view, "Виды МП и ставки").callback(opening)
        lines = opening.edit_original_response.await_args.kwargs["content"].splitlines()
        self.assertCountEqual(lines, [
            "Капт — 10 очк.; итог: вкл, победа +3, MVP +5",
            "Гонки — 7 очк.; итог: выкл, победа +0, MVP +0",
        ])
        for path, admin, expected in (
            ("мп запись отчёт", False, [("Капт", "1")]),
            ("мп виды отключить", False, [("Капт — 10 очк.", "1")]),
            ("мп редактировать", False, []),
            ("мп редактировать", True, [("Капт — 10 очк.", "1")]),
        ):
            with self.subTest(path=path, admin=admin):
                request = self.interaction(OWNER, MANAGER, admin=admin)
                await self.command(path)._invoke_autocomplete(request, "вид", SimpleNamespace(вид="кАп"))
                options = request.response.autocomplete.await_args.args[0]
                self.assertEqual([(x.name, x.value) for x in options], expected)
