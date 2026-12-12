"""Черновики, повторные отчёты и сверка баллов из пользовательского меню."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from lafamily.errors import UserError
from lafamily.modules.events.models import Draft
from tests.modules.test_behavior_discord import GUILD, OWNER, CHANNEL, ORGANIZER, SECOND, THIRD, member
from tests.modules.test_behavior_signup import EventMenuCase


def participant(user_id):
    selected = MagicMock(spec=discord.Member)
    selected.id = int(user_id)
    selected.bot = False
    return selected


class ReportTests(EventMenuCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.kind = self.store.set_type(GUILD, OWNER, "Заезд", 10, 3, 5)
        self.guild.fetch_member = AsyncMock(side_effect=member)
        self.publication = SimpleNamespace(id=900, edit=AsyncMock())
        self.channel.send = AsyncMock(return_value=self.publication)
        self.channel.get_partial_message.return_value = self.publication

    def draft(self, *players):
        return Draft(GUILD, OWNER, CHANNEL, self.kind["id"], "Заезд", 10, "2026-01-03T09:00:00Z",
                     members=list(players), win_enabled=True, available_win_bonus=3, available_mvp_bonus=5)

    def form_view(self, *players):
        view = self.bot.events.new_view(self.draft(*players))
        self.addCleanup(view.finish)
        return view

    def scores(self):
        return {r["user_id"]: r["points"] for r in self.store.statistics(GUILD, ("2025", "2027"))}

    def organizer(self):
        return self.interaction(OWNER, ORGANIZER)

    async def test_result_mvp_and_clear_through_ui_then_confirm_only_once(self):
        view = self.form_view()
        second, third = participant(SECOND), participant(THIRD)
        view.select_members._values = [second, third]
        await view.select_members.callback(self.organizer())
        view.select_mvp._values = [third]
        await view.select_mvp.callback(self.organizer())
        self.assertEqual(view.draft.mvp_id, THIRD)
        await self.button(view, "Очистить состав").callback(self.organizer())
        self.assertEqual(view.draft.members, [])
        self.assertIsNone(view.draft.mvp_id)
        self.assertTrue(view.confirm.disabled)
        view.select_members._values = [second, third]
        await view.select_members.callback(self.organizer())
        view.select_outcome._values = ["win"]
        await view.select_outcome.callback(self.organizer())
        view.select_mvp._values = [second]
        await view.select_mvp.callback(self.organizer())
        self.assertEqual(self.scores(), {})
        self.assertFalse(view.confirm.disabled)
        confirmed = self.organizer()
        await view.confirm.callback(confirmed)
        self.assertEqual(self.scores(), {SECOND: 18, THIRD: 13})
        self.assertEqual(self.store.report(GUILD, 1)["message_id"], "900")
        self.assertIn("Отчёт #1 сохранён", confirmed.edit_original_response.await_args.kwargs["view"].children[0].content)
        with self.assertRaises(UserError):
            await view.confirm.callback(self.organizer())
        self.assertEqual(self.scores(), {SECOND: 18, THIRD: 13})
        self.channel.send.assert_awaited_once()

    async def test_duplicate_requires_ack_and_reconfirmation_or_can_be_discarded(self):
        self.store.create_report(self.draft(SECOND))
        view = self.form_view(SECOND)
        view.select_outcome._values = ["no_win"]
        await view.select_outcome.callback(self.organizer())
        attempt = self.organizer()
        await self.private_error(view, attempt, view.confirm, view.confirm.callback(attempt), "похожие отчёты: #1")
        await self.button(view, "Разрешить похожий отчёт").callback(self.organizer())
        self.assertEqual(self.scores(), {SECOND: 10})
        await view.confirm.callback(self.organizer())
        self.assertEqual(self.scores(), {SECOND: 20})
        other = self.form_view(SECOND)
        await other.allow_duplicate.callback(self.organizer())
        cancel = self.organizer()
        await other.discard.callback(cancel)
        self.assertIn("не начислялись", cancel.edit_original_response.await_args.kwargs["view"].children[0].content)
        with self.assertRaises(UserError):
            await other.confirm.callback(self.organizer())
        self.assertEqual(self.scores(), {SECOND: 20})
        self.channel.send.assert_awaited_once()

    async def test_private_voice_picker_rechecks_access_and_deduplicates_before_public_edit(self):
        view = self.form_view(SECOND)
        request = self.organizer()
        request.message = SimpleNamespace(edit=AsyncMock())
        await self.button(view, "Добавить из голосового").callback(request)
        picker = request.edit_original_response.await_args.kwargs["view"]
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id, channel.guild = 818, self.guild
        channel.members = [member(SECOND), member(THIRD), SimpleNamespace(bot=True, id=900)]
        channel.permissions_for.return_value = discord.Permissions.none()
        self.guild.fetch_channel.return_value = channel
        picker.channel_select._values = [channel]
        denied = self.organizer()
        await self.private_error(picker, denied, picker.channel_select,
                                 picker.channel_select.callback(denied), "нет доступа")
        request.message.edit.assert_not_awaited()
        self.assertEqual(view.draft.members, [SECOND])
        channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        allowed = self.organizer()
        await picker.channel_select.callback(allowed)
        self.assertEqual(view.draft.members, [SECOND, THIRD])
        self.assertEqual(view.draft.voice_channel_id, "818")
        request.message.edit.assert_awaited_once()
        self.assertTrue(picker.is_finished())
        self.assertIn("добавлено: 1", allowed.edit_original_response.await_args.kwargs["content"])
        self.assertEqual(self.scores(), {})

    async def test_saved_report_edits_apply_only_after_admin_confirmation(self):
        number = self.store.create_report(self.draft(SECOND, THIRD))["id"]
        self.store.attach_message(GUILD, number, "900")
        find = await self.form(await self.events(admin=True), "Посмотреть отчёт", admin=True)
        find.fields["number"].component._value = str(number)
        opening = self.submit(admin=True)
        await find.on_submit(opening)
        view = opening.edit_original_response.await_args.kwargs["view"]
        action = self.interaction(admin=True)
        await self.button(view, "Исправить отчёт").callback(action)
        editor = action.response.edit_message.await_args.kwargs["view"]

        details = await self.form(editor, "Дата и примечание", admin=True)
        details.fields["note"].component._value = "  Финиш  "
        details.fields["date"].component._value = "2026-01-05 13:15"
        preview = self.submit(admin=True)
        await details.on_submit(preview)
        self.assertEqual(self.store.report(GUILD, number)["note"], "")
        await preview.edit_original_response.await_args.kwargs["view"].confirm.callback(self.interaction(admin=True))
        saved = self.store.report(GUILD, number)
        self.assertEqual(saved["note"], "Финиш")
        self.assertTrue(saved["occurred_at"].startswith("2026-01-05T10:15:00"))

        result = await self.form(editor, "Итог, MVP и бонусы", admin=True)
        result.fields["outcome"].component._values = ["win"]
        result.fields["mvp"].component._values = [participant(THIRD)]
        result.fields["win_bonus"].component._value = "2"
        result.fields["mvp_bonus"].component._value = "7"
        edit = self.submit(admin=True)
        await result.on_submit(edit)
        payload = edit.edit_original_response.await_args.kwargs
        self.assertIn("20 → 31", payload["content"])
        self.assertEqual(self.scores(), {SECOND: 10, THIRD: 10})
        await payload["view"].confirm.callback(self.interaction(admin=True))
        self.assertEqual(self.scores(), {SECOND: 12, THIRD: 19})

        viewer = self.interaction(THIRD)
        command = self.command("мп посмотреть")
        await command.callback(command.binding, viewer, number)
        viewer.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        card = viewer.edit_original_response.await_args.kwargs["embed"]
        fields = {item.name: item.value for item in card.fields}
        self.assertIn("МП #1", card.title)
        self.assertEqual(fields["Примечание"], "Финиш")
        self.assertEqual(fields["Очки каждому"], "12")
        self.assertIn(f"<@{THIRD}>", fields["MVP"])
        self.assertIn("всего 19", fields["MVP"])
        self.assertEqual(card, self.publication.edit.await_args.kwargs["embed"])
