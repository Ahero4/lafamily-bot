"""Публичная карточка и проверка прав в интерфейсе ведомостей."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from lafamily.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft, new_direct_report_request_id
from lafamily.modules.events.ranked_payouts import (
    PayoutDraftAction,
    open_ranked_payout,
    publish_ranked_payout,
    ranked_admin_view,
)
from lafamily.modules.events.time import week_range


GUILD_ID = 111111111111111111
ADMIN_ID = 222222222222222222
CHANNEL_ID = 333333333333333333
MESSAGE_ID = 444444444444444444
PLAYERS = ('555555555555555555', '666666666666666666')
PERIOD = week_range(now=datetime(2026, 11, 26, 12, tzinfo=UTC))


class RankedPayoutUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        guild_id, admin_id, channel_id = map(str, (GUILD_ID, ADMIN_ID, CHANNEL_ID))
        kind = self.store.set_type(guild_id, admin_id, 'МП', 10)
        self.store.create_report(Draft(
            guild_id=guild_id, organizer_id=admin_id, channel_id=channel_id,
            type_id=kind['id'], type_name=kind['name'], points=10,
            occurred_at=PERIOD[0], members=list(PLAYERS),
        ))
        self.message = SimpleNamespace(id=MESSAGE_ID, author=SimpleNamespace(id=9), edit=AsyncMock())
        self.sent = []
        self.lose_at = None
        self.channel = SimpleNamespace(id=CHANNEL_ID, send=AsyncMock(side_effect=self.send_public),
                                       history=self.history, permissions_for=Mock(return_value=discord.Permissions.all()))
        self.guild = SimpleNamespace(
            me=object(),
            get_member=Mock(return_value=None),
            fetch_member=AsyncMock(side_effect=OSError('member details unavailable')),
            get_channel_or_thread=Mock(return_value=SimpleNamespace(get_partial_message=lambda number: self.message)),
        )
        self.client = SimpleNamespace(config=SimpleNamespace(guild_id=GUILD_ID),
                                      user=self.message.author, store=self.store)

    async def send_public(self, *, embeds, **kwargs):
        message = self.message if not self.sent else SimpleNamespace(
            id=MESSAGE_ID + len(self.sent), author=self.client.user, edit=AsyncMock(),
        )
        message.embeds = embeds
        message.channel = self.channel
        self.sent.append(message)
        if self.lose_at == len(self.sent):
            raise OSError('Discord posted the message but the reply was lost')
        return message

    async def history(self, limit, after=None):
        for message in self.sent[-1:] if limit == 1 else self.sent:
            if after is None or message.id > after.id:
                yield message

    def interaction(self, *, admin=True, message=None, values=()):
        response = SimpleNamespace(defer=AsyncMock(), type=None, is_done=lambda: False, send_message=AsyncMock())
        return SimpleNamespace(
            user=SimpleNamespace(id=ADMIN_ID, bot=False), client=self.client,
            id=999999999999999999, guild_id=GUILD_ID, guild=self.guild,
            permissions=discord.Permissions(administrator=admin),
            channel_id=CHANNEL_ID, channel=self.channel, message=message,
            response=response, edit_original_response=AsyncMock(), data={'values': list(values)},
        )

    async def test_create_posts_draft_in_channel_before_adding_admin_controls(self):
        admin = self.interaction()
        with patch('lafamily.modules.events.ranked_payouts.week_range', return_value=PERIOD):
            await open_ranked_payout(admin, self.store, 100, -1)
        admin.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        public = self.channel.send.call_args.kwargs
        self.assertEqual([embed.title for embed in public['embeds']], ['6-й ранг', '5-й ранг'])
        self.assertNotIn('view', public)
        self.assertEqual(public['allowed_mentions'].to_dict(), {'parse': []})
        published = self.message.edit.call_args.kwargs
        self.assertTrue(published['view'].is_persistent())
        self.assertEqual(self.store.payout_sheet(str(GUILD_ID), 1)['draft_message_id'], str(MESSAGE_ID))

    async def test_opening_with_rules_displays_mp_count_between_points_and_rank(self):
        guild, admin, channel = map(str, (GUILD_ID, ADMIN_ID, CHANNEL_ID))
        kind = self.store.set_type(guild, admin, "МП", 10)
        self.store.create_report(Draft(
            guild, admin, channel, kind["id"], kind["name"], 10, PERIOD[0],
            members=[PLAYERS[0]], request_id=new_direct_report_request_id(),
        ))
        interaction = self.interaction()
        with patch("lafamily.modules.events.ranked_payouts.week_range", return_value=PERIOD):
            await open_ranked_payout(interaction, self.store, 100, -1, rank6_min_mp=1, rank6_min_points=20)
        sheet = self.store.payout_sheet(guild, 1)
        payload = await ranked_admin_view(interaction, self.store, sheet)
        description = payload["embeds"][0].description
        self.assertIn(f"<@{PLAYERS[0]}> · 20 баллов · 1 МП · 6-й ранг", description)
        self.assertIn(f"<@{PLAYERS[1]}> · 10 баллов · 0 МП · 5-й ранг", description)

        approved = self.store.transition_payout(guild, admin, sheet["id"], "approved", sheet["revision"])
        legacy = dict(approved, rows=[
            {key: value for key, value in row.items() if key != "mp_count"} for row in approved["rows"]
        ])
        payload = await ranked_admin_view(interaction, self.store, legacy)
        self.assertIn(f"<@{PLAYERS[0]}> · 20 баллов · МП —", payload["embeds"][0].description)

    async def test_reopening_after_lost_reply_restores_original_draft(self):
        self.lose_at = 1
        with patch('lafamily.modules.events.ranked_payouts.week_range', return_value=PERIOD):
            with self.assertRaisesRegex(UserError, 'не подтвердил'):
                await open_ranked_payout(self.interaction(), self.store, 100, -1)
            retry = self.interaction()
            retry.id += 1
            await open_ranked_payout(retry, self.store, 100, -1)
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.store.payout_sheets(str(GUILD_ID))), 1)
        self.assertEqual(self.store.payout_sheet(str(GUILD_ID), 1)['draft_message_id'], str(MESSAGE_ID))
        self.assertTrue(self.message.edit.await_args.kwargs['view'].is_persistent())

    def prepared(self):
        sheet = self.store.create_ranked_payout(
            str(GUILD_ID), str(ADMIN_ID), 'test-draft', PERIOD, 100, str(CHANNEL_ID),
        )
        for player, rank in zip(PLAYERS, ('6', '5')):
            sheet = self.store.edit_ranked_payout(
                str(GUILD_ID), str(ADMIN_ID), sheet['id'], sheet['revision'], player, rank,
            )
        return self.store.bind_payout_draft(str(GUILD_ID), sheet['id'], str(CHANNEL_ID), str(MESSAGE_ID))

    async def test_approval_requires_admin_current_revision_and_exact_public_message(self):
        sheet = self.prepared()
        action = PayoutDraftAction(sheet, 1, 'approve')
        for admin, message in ((False, self.message), (True, SimpleNamespace(id=MESSAGE_ID + 1))):
            interaction = self.interaction(admin=admin, message=message)
            await action.callback(interaction)
            interaction.response.send_message.assert_awaited_once()
            self.assertEqual(self.store.payout_sheet(str(GUILD_ID), sheet['id'])['state'], 'prepared')
        interaction = self.interaction(message=self.message)
        recovered = await PayoutDraftAction.from_custom_id(
            interaction, action.item, action.template.fullmatch(action.custom_id),
        )
        await recovered.callback(interaction)
        approved = self.store.payout_sheet(str(GUILD_ID), sheet['id'])
        self.assertEqual(approved['state'], 'approved')
        self.assertEqual([row['amount'] for row in approved['rows']], [60, 40])
        self.assertIsNone(self.message.edit.call_args.kwargs['view'])

    async def test_cancel_requires_private_confirmation_and_removes_public_actions(self):
        sheet = self.prepared()
        action = PayoutDraftAction(sheet, 1, 'cancel')
        self.assertEqual(action.item.style, discord.ButtonStyle.danger)
        for admin, message in ((False, self.message), (True, SimpleNamespace(id=MESSAGE_ID + 1))):
            interaction = self.interaction(admin=admin, message=message)
            await action.callback(interaction)
            interaction.response.send_message.assert_awaited_once()
        interaction = self.interaction(message=self.message)
        recovered = await PayoutDraftAction.from_custom_id(
            interaction, action.item, action.template.fullmatch(action.custom_id),
        )
        await recovered.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(self.store.payout_sheet(str(GUILD_ID), sheet['id'])['state'], 'prepared')
        confirmation = interaction.edit_original_response.call_args.kwargs['view']
        with self.assertRaises(UserError):
            await confirmation.confirm.callback(self.interaction(admin=False))
        await confirmation.confirm.callback(self.interaction())
        cancelled = self.store.payout_sheet(str(GUILD_ID), sheet['id'])
        self.assertEqual(cancelled['state'], 'cancelled')
        public = self.message.edit.await_args.kwargs
        self.assertIn('Отменена', public['content'])
        self.assertEqual(public['embeds'], [])
        self.assertIsNone(public['view'])
        archived = await ranked_admin_view(self.interaction(), self.store, cancelled)
        self.assertIn('Отменена', archived['embeds'][0].description)
        self.assertNotIn('Сумма к выдаче', archived['embeds'][0].description)
        self.guild.fetch_member.assert_not_awaited()

    async def test_stale_cancel_confirmation_preserves_changed_draft(self):
        sheet = self.prepared()
        interaction = self.interaction(message=self.message)
        await PayoutDraftAction(sheet, 1, 'cancel').callback(interaction)
        confirmation = interaction.edit_original_response.call_args.kwargs['view']
        self.store.edit_ranked_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'],
                                      sheet['revision'], PLAYERS[0], 'exclude')
        with self.assertRaises(UserError):
            await confirmation.confirm.callback(self.interaction())
        self.assertEqual(self.store.payout_sheet(str(GUILD_ID), sheet['id'])['state'], 'prepared')
        self.message.edit.assert_not_awaited()

    async def test_publication_requires_paid_and_includes_all_pages_without_mentions(self):
        sheet = self.prepared()
        for state in ('prepared', 'approved'):
            with self.subTest(state=state), self.assertRaises(UserError):
                await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
            self.channel.send.assert_not_awaited()
            if state == 'prepared':
                self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'], 'approved', sheet['revision'])
        paid = self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'], 'paid')
        paid['rows'] = [
            dict(user_id=str(700000000000000000 + index), points=10, rank=6 if index < 43 else 5,
                 amount=2, excluded=False)
            for index in range(46)
        ]
        self.lose_at = 2
        with patch.object(self.store, 'payout_sheet', return_value=paid):
            with self.assertRaisesRegex(UserError, 'страницы 2'):
                await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
            retry = self.interaction()
            retry.id += 1
            await publish_ranked_payout(retry, self.store, sheet['id'])
            await publish_ranked_payout(self.interaction(), self.store, sheet['id'])

        sent = [call.kwargs for call in self.channel.send.call_args_list]
        self.assertEqual(len(sent), 3)
        visible = '\n'.join(embed.description for part in sent for embed in part['embeds'])
        for row in paid['rows']:
            self.assertEqual(visible.count(f'<@{row["user_id"]}>'), 1)
        for part in sent:
            self.assertEqual(part['allowed_mentions'].to_dict(), {'parse': []})
            self.assertLessEqual(sum(len(embed) for embed in part['embeds']), 6000)

    async def bank_modal(self, sheet):
        admin = self.interaction()
        admin.response.send_modal = AsyncMock()
        view = (await ranked_admin_view(admin, self.store, sheet))["view"]
        button = next(item for item in view.children
                      if isinstance(item, discord.ui.Button) and item.label == "Изменить банк")
        await button.callback(admin)
        admin.response.send_modal.assert_awaited_once()
        return admin.response.send_modal.await_args.args[0]

    async def test_change_bank_rechecks_access_and_updates_original_card(self):
        sheet = self.prepared()
        modal = await self.bank_modal(sheet)
        self.assertEqual(modal.bank.default, "100")
        modal.bank._value = "250"

        guild_id = str(GUILD_ID)
        revoked = self.interaction(admin=False)
        wrong_owner = self.interaction()
        wrong_owner.user.id += 1
        for invalid in (revoked, wrong_owner):
            with self.subTest(user=invalid.user.id, admin=invalid.permissions.administrator):
                with self.assertRaises(UserError):
                    await modal.on_submit(invalid)
        self.assertEqual(self.store.payout_sheet(guild_id, sheet["id"]), sheet)
        self.message.edit.assert_not_awaited()

        admin = self.interaction()
        await modal.on_submit(admin)
        current = self.store.payout_sheet(guild_id, sheet["id"])
        self.assertEqual((current["bank"], current["revision"]), (250, sheet["revision"] + 1))
        self.assertEqual(current["draft_message_id"], str(MESSAGE_ID))
        self.channel.send.assert_not_awaited()
        public = self.message.edit.await_args.kwargs
        self.assertIn("$250", public["content"])
        self.assertIn("$150", public["embeds"][0].description)
        self.assertIn("$100", public["embeds"][1].description)
        private = admin.edit_original_response.await_args.kwargs["embeds"][0]
        self.assertIn("$250", private.description)

    async def test_lost_discord_edit_keeps_bank_and_does_not_apply_stale_retry(self):
        sheet = self.prepared()
        modal = await self.bank_modal(sheet)
        modal.bank._value = "250"
        self.message.edit.side_effect = OSError("Discord edit response was lost")

        submitted = self.interaction()
        await modal.on_submit(submitted)
        current = self.store.payout_sheet(str(GUILD_ID), sheet["id"])
        self.assertEqual((current["bank"], current["revision"]), (250, sheet["revision"] + 1))
        self.assertIn("не удалось обновить", submitted.edit_original_response.await_args.kwargs["embeds"][0].description)
        with self.assertRaises(UserError):
            await modal.on_submit(self.interaction())
        self.assertEqual(self.store.payout_sheet(str(GUILD_ID), sheet["id"]), current)
        self.channel.send.assert_not_awaited()

    async def test_admin_picker_displays_receipt_status_for_selected_player(self):
        sheet = self.prepared()
        sheet = self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'], 'approved', sheet['revision'])
        notice = {'user_id': PLAYERS[0], 'acknowledged_at': '2026-11-29T12:00:00Z', 'message_id': str(MESSAGE_ID)}
        admin = self.interaction(values=(PLAYERS[0],))
        with patch.object(self.store, 'payout_notices', return_value=[notice]):
            payload = await ranked_admin_view(admin, self.store, sheet)
            view = payload['view']
            self.assertTrue(await view.interaction_check(admin))
            await view.children[0].callback(admin)
        private = admin.edit_original_response.call_args.kwargs
        self.assertIn(f'→ <@{PLAYERS[0]}>', private['embeds'][0].description)
        self.assertIn('Ознакомлен', private['embeds'][0].description)
        self.assertIn('Показать уведомление', [item.label for item in private['view'].children
                                                if isinstance(item, discord.ui.Button)])

    async def test_picker_uses_display_names_and_reuses_fetched_label_after_selection(self):
        sheet = self.prepared()
        self.guild.get_member.side_effect = lambda ident: (
            SimpleNamespace(display_name='Tony Molchyn | 4784') if ident == int(PLAYERS[0]) else None
        )
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = SimpleNamespace(display_name='Alex Quinn | 1717')
        admin = self.interaction(values=(PLAYERS[1],))
        view = (await ranked_admin_view(admin, self.store, sheet))['view']
        select = view.children[0]
        self.assertEqual([(option.label, option.value) for option in select.options],
                         [('Tony Molchyn | 4784', PLAYERS[0]), ('Alex Quinn | 1717', PLAYERS[1])])
        await select.callback(admin)
        replaced = admin.edit_original_response.await_args.kwargs['view'].children[0]
        self.assertEqual([option.label for option in replaced.options if option.default], ['Alex Quinn | 1717'])
        self.guild.fetch_member.assert_awaited_once_with(int(PLAYERS[1]))

    async def test_picker_has_descriptive_fallback_when_member_lookup_fails(self):
        view = (await ranked_admin_view(self.interaction(), self.store, self.prepared()))['view']
        for option in view.children[0].options:
            self.assertTrue(option.label.startswith('Участник'))
            self.assertNotIn(option.value, option.label)
