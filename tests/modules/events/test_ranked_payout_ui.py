"""Публичная карточка и проверка прав в интерфейсе ведомостей."""

import asyncio
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.events.models import Draft, new_direct_report_request_id
from lafamily.modules.events.payout_notices import PayoutNoticeButton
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
                                      user=self.message.author, store=self.store,
                                      backups=SimpleNamespace(restoring=False), is_ready=lambda: True)

    async def send_public(self, *, embeds, channel=None, **kwargs):
        message = self.message if not self.sent else SimpleNamespace(
            id=MESSAGE_ID + len(self.sent), author=self.client.user, edit=AsyncMock(),
        )
        message.embeds = embeds
        message.channel = channel or self.channel
        message.content = kwargs["content"]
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

    async def test_approved_publication_includes_all_pages_without_mentions(self):
        sheet = self.prepared()
        with self.assertRaises(UserError):
            await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
        approved = self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'],
                                                'approved', sheet['revision'])
        with self.assertRaises(UserError):
            await publish_ranked_payout(self.interaction(admin=False), self.store, sheet['id'])
        self.channel.send.assert_not_awaited()
        approved['rows'] = [
            dict(user_id=str(700000000000000000 + index), points=10, rank=6 if index < 43 else 5,
                 amount=2, excluded=False)
            for index in range(46)
        ]
        self.lose_at = 2
        with patch.object(self.store, 'payout_sheet', return_value=approved):
            with self.assertRaisesRegex(UserError, 'страницы 2'):
                await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
            retry = self.interaction()
            retry.id += 1
            await publish_ranked_payout(retry, self.store, sheet['id'])
            await publish_ranked_payout(self.interaction(), self.store, sheet['id'])

        sent = [call.kwargs for call in self.channel.send.call_args_list]
        self.assertEqual(len(sent), 3)
        visible = '\n'.join(embed.description for part in sent for embed in part['embeds'])
        for row in approved['rows']:
            self.assertEqual(visible.count(f'<@{row["user_id"]}>'), 1)
        self.assertIn('$2', visible)
        self.assertNotIn('✅ Выплачено', visible)
        for part in sent:
            self.assertEqual(part['allowed_mentions'].to_dict(), {'parse': []})
            self.assertLessEqual(sum(len(embed) for embed in part['embeds']), 6000)

        cancelled = self.store.create_ranked_payout(
            str(GUILD_ID), str(ADMIN_ID), 'cancelled-draft', PERIOD, 100, str(CHANNEL_ID),
        )
        self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), cancelled['id'],
                                     'cancelled', cancelled['revision'])
        with self.assertRaises(UserError):
            await publish_ranked_payout(self.interaction(), self.store, cancelled['id'])
        self.assertEqual(self.channel.send.await_count, 3)

    def approve(self):
        sheet = self.prepared()
        return self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'],
                                            'approved', sheet['revision'])

    def bind_notice(self, sheet, user_id):
        guild, admin, channel = map(str, (GUILD_ID, ADMIN_ID, CHANNEL_ID))
        self.store.set_payout_notice_channel(guild, admin, channel)
        self.store.claim_payout_notice(guild, sheet['id'], user_id, channel, '0')
        message_id = int(user_id) + 100
        self.store.bind_payout_notice(guild, sheet['id'], user_id, channel, str(message_id))
        token = 'a' * 24
        embed = discord.Embed(description='Выдана премия. Нажмите «Подтвердить».')
        embed.set_footer(text=f'LaFamily · выплата #{sheet["id"]} · {token}')
        notice = SimpleNamespace(id=message_id, author=self.client.user,
                                 embeds=[embed], edit=AsyncMock())
        return PayoutNoticeButton(sheet['id'], user_id, token), notice

    async def click_notice(self, notice_info, user_id):
        button, notice = notice_info
        recipient = self.interaction(admin=False, message=notice)
        recipient.user.id = int(user_id)
        await button.callback(recipient)
        return recipient

    def attach_public_channels(self, *channels):
        def get_partial_messageable(channel_id, *, guild_id):
            self.assertEqual(guild_id, GUILD_ID)
            channel = next(item for item in channels if item.id == channel_id)

            def get_partial_message(message_id):
                message = next(item for item in self.sent if item.channel is channel and item.id == message_id)
                return SimpleNamespace(fetch=AsyncMock(return_value=message))

            return SimpleNamespace(get_partial_message=get_partial_message)

        self.client.get_partial_messageable = get_partial_messageable

    def display_public_edits(self, message):
        async def edit(*, content, embeds, allowed_mentions, **kwargs):
            self.assertEqual(allowed_mentions.to_dict(), {'parse': []})
            message.content = content
            message.embeds = embeds

        message.edit.side_effect = edit
        return edit

    def assert_player_payment(self, message, player, amount, *, confirmed):
        row, = (line for embed in message.embeds for line in embed.description.splitlines()
                if line.startswith(f'<@{player}>'))
        self.assertIn(f'${amount}', row)
        if confirmed:
            self.assertIn('✅ Выплачено', row)
        else:
            self.assertNotIn('✅', row)
            self.assertIn('Ожидает подтверждения', row)

    async def test_public_pages_follow_recipient_confirmation_and_preserve_confirmed_state(self):
        from lafamily.modules.events.ranked_payouts import PayoutPublicationUpdates

        sheet = self.approve()
        first_notice = self.bind_notice(sheet, PLAYERS[0])
        second_notice = self.bind_notice(sheet, PLAYERS[1])
        await self.click_notice(first_notice, PLAYERS[0])
        second_channel = SimpleNamespace(
            id=CHANNEL_ID + 1, history=self.history, permissions_for=self.channel.permissions_for,
        )
        async def send_to_second_channel(**kwargs):
            return await self.send_public(channel=second_channel, **kwargs)

        second_channel.send = AsyncMock(side_effect=send_to_second_channel)
        self.attach_public_channels(self.channel, second_channel)
        for channel in (self.channel, second_channel):
            interaction = self.interaction()
            interaction.channel, interaction.channel_id = channel, channel.id
            await publish_ranked_payout(interaction, self.store, sheet['id'])

        identities = [(message.channel.id, message.id, message.embeds[0].footer.text) for message in self.sent]
        for message in self.sent:
            self.assert_player_payment(message, PLAYERS[0], 60, confirmed=True)
            self.assert_player_payment(message, PLAYERS[1], 40, confirmed=False)
            self.display_public_edits(message)

        outsider = await self.click_notice(second_notice, PLAYERS[0])
        outsider.response.send_message.assert_awaited_once()
        updates = PayoutPublicationUpdates(self.client)
        self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'], 'paid')
        await updates.poll()
        for message in self.sent:
            self.assertIn('Выплачена', message.content)
            self.assert_player_payment(message, PLAYERS[1], 40, confirmed=False)
        await self.click_notice(second_notice, PLAYERS[1])
        await updates.poll()

        for message in self.sent:
            self.assert_player_payment(message, PLAYERS[1], 40, confirmed=True)
        self.assertEqual([(m.channel.id, m.id, m.embeds[0].footer.text) for m in self.sent], identities)
        self.channel.send.assert_awaited_once()
        second_channel.send.assert_awaited_once()

    async def test_confirmation_during_public_edit_survives_failed_retry_and_restart(self):
        from lafamily.modules.events.ranked_payouts import PayoutPublicationUpdates

        sheet = self.approve()
        first_notice, second_notice = [self.bind_notice(sheet, user_id) for user_id in PLAYERS]
        self.attach_public_channels(self.channel)
        await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
        message = self.sent[0]
        display = self.display_public_edits(message)
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed_edit(**kwargs):
            started.set()
            await resume.wait()
            await display(**kwargs)

        message.edit.side_effect = delayed_edit
        await self.click_notice(first_notice, PLAYERS[0])
        updates = PayoutPublicationUpdates(self.client)
        edit_task = asyncio.create_task(updates.poll())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(self.click_notice(second_notice, PLAYERS[1]), 1)
        finally:
            resume.set()
            await asyncio.wait_for(edit_task, 1)

        self.assert_player_payment(message, PLAYERS[0], 60, confirmed=True)
        self.assert_player_payment(message, PLAYERS[1], 40, confirmed=False)
        message.edit.side_effect = OSError('temporary Discord edit failure')
        await updates.poll()
        self.assert_player_payment(message, PLAYERS[1], 40, confirmed=False)

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'restart.sqlite'
            with closing(sqlite3.connect(database)) as target:
                self.store.db.backup(target)
            with closing(Store(database)) as reopened:
                self.client.store = reopened
                self.display_public_edits(message)
                with patch('lafamily.modules.events.ranked_payouts.time.time', return_value=4_000_000_000):
                    await PayoutPublicationUpdates(self.client).poll()
        self.assert_player_payment(message, PLAYERS[1], 40, confirmed=True)
        self.channel.send.assert_awaited_once()

    async def test_old_paid_post_is_updated_after_database_migration(self):
        from lafamily.modules.events.ranked_payouts import PayoutPublicationUpdates

        sheet = self.approve()
        first_notice = self.bind_notice(sheet, PLAYERS[0])
        self.store.transition_payout(str(GUILD_ID), str(ADMIN_ID), sheet['id'], 'paid')
        await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
        message = self.sent[0]
        # В 0.6.35 пост имел тот же footer, но не содержал статусов в строках.
        key = (str(GUILD_ID), sheet['id'], str(CHANNEL_ID), 1)
        token = hashlib.sha256(f'payout-post:{key}:{sheet["request_id"]}:{sheet["approved_at"]}'.encode())
        legacy_footer = f'Ведомость #{sheet["id"]} · {token.hexdigest()[:24]}'
        message.embeds[0].set_footer(text=legacy_footer)
        for embed in message.embeds:
            embed.description = embed.description.replace(' | Ожидает подтверждения', '')
        await self.click_notice(first_notice, PLAYERS[0])
        self.assertNotIn('✅', message.embeds[0].description)

        self.attach_public_channels(self.channel)
        self.display_public_edits(message)
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'legacy.sqlite'
            with closing(sqlite3.connect(database)) as target:
                self.store.db.backup(target)
                target.executescript("""
                    ALTER TABLE payout_sheets DROP COLUMN post_revision;
                    ALTER TABLE payout_posts DROP COLUMN rendered_revision;
                    ALTER TABLE payout_posts DROP COLUMN render_retry_after;
                """)
            with closing(Store(database)) as reopened:
                self.client.store = reopened
                await PayoutPublicationUpdates(self.client).poll()
        self.assert_player_payment(message, PLAYERS[0], 60, confirmed=True)
        self.assert_player_payment(message, PLAYERS[1], 40, confirmed=False)
        self.assertEqual(message.embeds[0].footer.text, legacy_footer)
        self.channel.send.assert_awaited_once()

    async def test_backup_restore_started_during_fetch_leaves_public_edit_pending(self):
        from lafamily.modules.events.ranked_payouts import PayoutPublicationUpdates

        sheet = self.approve()
        await publish_ranked_payout(self.interaction(), self.store, sheet['id'])
        message = self.sent[0]
        await self.click_notice(self.bind_notice(sheet, PLAYERS[0]), PLAYERS[0])

        async def fetch():
            self.client.backups.restoring = True
            return message

        partial = SimpleNamespace(fetch=AsyncMock(side_effect=fetch))
        self.client.get_partial_messageable = Mock(
            return_value=SimpleNamespace(get_partial_message=Mock(return_value=partial)),
        )
        updates = PayoutPublicationUpdates(self.client)
        await updates.poll()
        partial.fetch.assert_awaited_once()
        message.edit.assert_not_awaited()

        self.client.backups.restoring = False
        self.attach_public_channels(self.channel)
        self.display_public_edits(message)
        await updates.poll()
        self.assert_player_payment(message, PLAYERS[0], 60, confirmed=True)
        message.edit.assert_awaited_once()
        self.channel.send.assert_awaited_once()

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

    async def test_rank_buttons_change_only_selected_player_and_preserve_exact_bank(self):
        sheet = self.prepared()
        admin = self.interaction(values=(PLAYERS[1],))
        menu = (await ranked_admin_view(admin, self.store, sheet))["view"]
        await next(item for item in menu.children if isinstance(item, discord.ui.Select)).callback(admin)
        guild = str(GUILD_ID)
        for label, rank, excluded in (
            ("6-й ранг", 6, False), ("Исключить", 6, True),
            ("Вернуть в расчёт", 6, False), ("5-й ранг", 5, False),
        ):
            menu = admin.edit_original_response.await_args.kwargs["view"]
            button = next(item for item in menu.children
                          if isinstance(item, discord.ui.Button) and item.label == label)
            with self.assertRaises(UserError):
                await button.callback(self.interaction(admin=False))
            self.assertEqual(self.store.payout_sheet(guild, sheet["id"]), sheet)
            admin = self.interaction()
            await button.callback(admin)
            sheet = self.store.payout_sheet(guild, sheet["id"])
            self.assertEqual({r["user_id"]: (r["rank"], r["excluded"]) for r in sheet["rows"]},
                             {PLAYERS[0]: (6, False), PLAYERS[1]: (rank, excluded)})
        action = PayoutDraftAction(sheet, 1, "approve")
        await action.callback(self.interaction(message=self.message))
        approved = self.store.payout_sheet(guild, sheet["id"])
        self.assertEqual({r["user_id"]: r["amount"] for r in approved["rows"]},
                         {PLAYERS[0]: 60, PLAYERS[1]: 40})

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
