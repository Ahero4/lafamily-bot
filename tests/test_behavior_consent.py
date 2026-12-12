"""Внутренние ошибки и отозванные права не должны менять решение игрока."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from lafamily.errors import UserError
from lafamily.modules.database_backups import RestoreView
from lafamily.modules.nickname_notifications import NicknameNoticeView
from lafamily.modules.onboarding import EntryView, RecoveryView, RejectModal
from tests.test_behavior_lifecycle import ACTOR, CHANNEL, BotCase, interaction


async def members():
    yield SimpleNamespace(id=ACTOR + 1, display_name="Wrong", roles=[], bot=False)
    yield SimpleNamespace(id=ACTOR + 2, display_name="Sin Bertoni | 123", roles=[], bot=False)
    yield SimpleNamespace(id=ACTOR + 3, display_name="Other", roles=[], bot=False)


class ConsentTests(BotCase):
    async def test_cancel_closes_prompt_and_late_consent_cannot_send_anything(self):
        admin = interaction(admin=True)
        view = NicknameNoticeView(self.store, admin, [ACTOR + 1])
        self.addCleanup(view.finish)
        await view.cancel.callback(admin)
        result = admin.edit_original_response.await_args.kwargs
        self.assertIn("отменено", result["content"])
        self.assertIsNone(result["view"])
        with self.assertRaisesRegex(UserError, "уже обработано"):
            await view.confirm.callback(interaction(admin=True))
        admin.guild.fetch_channel.assert_not_awaited()
        admin.channel.send.assert_not_awaited()

    async def test_only_confirming_owner_may_tag_unchanged_names_from_initial_selection(self):
        admin = interaction(admin=True)
        admin.guild.fetch_members = Mock(side_effect=lambda **kwargs: members())
        view = NicknameNoticeView(self.store, admin, [ACTOR + 1, ACTOR + 2, ACTOR + 1])
        self.addCleanup(view.finish)
        stranger = interaction(actor=ACTOR + 1, admin=True)
        with self.assertRaisesRegex(UserError, "только администратор") as denied:
            await view.confirm.callback(stranger)
        stranger.response.is_done.return_value = True
        await view.on_error(stranger, denied.exception, view.confirm)
        stranger.followup.send.assert_awaited_once_with(str(denied.exception), ephemeral=True)
        stranger.guild.fetch_channel.assert_not_awaited()
        self.assertFalse(view.is_finished())
        await view.confirm.callback(admin)
        admin.guild.fetch_channel.assert_awaited_once_with(CHANNEL)
        admin.channel.send.assert_awaited_once()
        sent = admin.channel.send.await_args.kwargs
        self.assertEqual(sent["content"].splitlines()[0], f"<@{ACTOR + 1}>")
        allowed = sent["allowed_mentions"].to_dict()
        self.assertEqual(allowed["users"], [ACTOR + 1])
        self.assertEqual(allowed["parse"], [])
        self.assertIn("Исключено после повторной проверки: **1**", admin.edit_original_response.await_args.kwargs["content"])
        self.assertTrue(view.is_finished())

    async def test_missing_identity_is_rejected_privately_before_creating_a_review_card(self):
        request = interaction()
        entry = EntryView(self.bot.onboarding)
        self.addCleanup(entry.stop)
        await entry.enter.callback(request)
        request.response.send_modal.assert_awaited_once()
        form = request.response.send_modal.await_args.args[0]
        self.addCleanup(form.stop)
        self.assertEqual(form.title, "Получение роли")
        self.assertEqual([item.label for item in form.children], ["Имя Фамилия", "Static ID"])
        submit = interaction()
        with self.assertRaisesRegex(UserError, "латиницей") as problem:
            await form.on_submit(submit)
        submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        submit.response.type = discord.InteractionResponseType.deferred_channel_message
        await form.on_error(submit, problem.exception)
        submit.edit_original_response.assert_awaited_once_with(content=str(problem.exception))
        submit.guild.fetch_channel.assert_not_awaited()

    async def test_unavailable_form_does_not_disclose_internal_details_or_edit_the_public_message(self):
        entry = EntryView(self.bot.onboarding)
        self.addCleanup(entry.stop)
        request = interaction()
        request.response.send_modal.side_effect = OSError("private application content")
        with self.assertRaises(OSError) as problem:
            await entry.enter.callback(request)
        with self.assertLogs("lafamily.errors", level="ERROR") as record:
            await entry.on_error(request, problem.exception, entry.enter)
        request.response.send_message.assert_awaited_once()
        error = request.response.send_message.await_args
        self.assertTrue(error.kwargs["ephemeral"])
        self.assertIn("Не удалось", error.args[0])
        self.assertNotIn("private application content", str((record.output, error.args)))
        request.edit_original_response.assert_not_awaited()

    async def test_orphaned_review_and_repair_buttons_recheck_permissions_on_submission(self):
        message = SimpleNamespace(edit=AsyncMock())
        reject = RejectModal(self.bot.onboarding, message)
        repair = RecoveryView(self.bot.onboarding)
        self.addCleanup(reject.stop)
        self.addCleanup(repair.stop)
        for action, callback, args in (
            (reject.on_submit, reject.on_error, ()),
            (repair.repair.callback, repair.on_error, (repair.repair,)),
        ):
            with self.subTest(action=action):
                event = interaction()
                event.message = message
                with self.assertRaisesRegex(UserError, "организатора") as denied:
                    await action(event)
                event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                event.response.type = discord.InteractionResponseType.deferred_channel_message
                await callback(event, denied.exception, *args)
                event.edit_original_response.assert_awaited_once_with(content=str(denied.exception))
                event.channel.send.assert_not_awaited()
                message.edit.assert_not_awaited()

    async def test_foreign_restore_confirmation_keeps_database_online_and_owner_can_cancel(self):
        admin = interaction(admin=True)
        request = SimpleNamespace(cleanup=Mock())
        view = RestoreView(self.bot.backups, admin, request)
        self.addCleanup(view.stop)
        other = interaction(actor=ACTOR + 1, admin=True)
        with self.assertRaisesRegex(UserError, "другому администратору") as denied:
            await view.confirm.callback(other)
        await view.on_error(other, denied.exception, view.confirm)
        other.response.send_message.assert_awaited_once_with(str(denied.exception), ephemeral=True)
        self.assertFalse(self.bot.backups.restoring)
        self.assertIsNone(self.bot.restore_request)
        self.assertFalse(view.is_finished())
        request.cleanup.assert_not_called()
        await view.cancel.callback(admin)
        request.cleanup.assert_called_once_with()
        self.assertTrue(view.is_finished())
        self.assertIn("База не изменена", admin.response.edit_message.await_args.kwargs["content"])
