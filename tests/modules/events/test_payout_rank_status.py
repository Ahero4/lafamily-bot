import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.storage.database import Store
from lafamily.modules.events.models import Draft
from lafamily.modules.events.time import week_range


class PayoutRankStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_confirmation_calls_role_sync_only_for_paid_status(self):
        guild_id = 111111111111111111
        admin_id = 222222222222222222
        player_id = '333333333333333333'
        channel_id = '444444444444444444'
        store = Store(':memory:')
        self.addCleanup(store.close)
        bot = FamilyBot(Config('fake', 1, guild_id, Path(':memory:')), store)
        self.addAsyncCleanup(bot.close)
        period = week_range()
        kind = store.set_type(str(guild_id), str(admin_id), 'МП', 10)
        store.create_report(Draft(str(guild_id), str(admin_id), channel_id, kind['id'], kind['name'], 10,
                                  period[0], members=[player_id]))
        sheet = store.create_ranked_payout(str(guild_id), str(admin_id), 'status-test', period, 100, channel_id)
        store.edit_ranked_payout(str(guild_id), str(admin_id), sheet['id'], sheet['revision'], player_id, '6')
        interaction = SimpleNamespace(
            guild_id=guild_id, guild=SimpleNamespace(id=guild_id), user=SimpleNamespace(id=admin_id),
            permissions=discord.Permissions(administrator=True), response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        points = bot.tree.get_command('баллы', guild=discord.Object(id=guild_id))
        status = points.get_command('ведомости').get_command('статус')

        async def complete(current, active_store, approved):
            updated = active_store.transition_payout(str(current.guild_id), str(current.user.id),
                                                    approved['id'], 'paid', revision=approved['revision'])
            return updated, 'Роли обновлены.'

        with patch('lafamily.modules.insights.complete_ranked_payout', new=AsyncMock(side_effect=complete)) as sync:
            await status.callback(interaction, sheet['id'], 'approved')
            dialog = interaction.edit_original_response.await_args.kwargs['view']
            await dialog.confirm.callback(interaction)
            sync.assert_not_awaited()
            approved = store.payout_sheet(str(guild_id), sheet['id'])
            self.assertEqual(approved['state'], 'approved')

            await status.callback(interaction, sheet['id'], 'paid')
            sync.assert_not_awaited()
            prompt = interaction.edit_original_response.await_args.kwargs
            self.assertIn('Бот сверит роли', prompt['content'])
            await prompt['view'].confirm.callback(interaction)
            sync.assert_awaited_once_with(interaction, store, approved)
            self.assertEqual(store.payout_sheet(str(guild_id), sheet['id'])['state'], 'paid')
            self.assertIn('Роли обновлены.', interaction.edit_original_response.await_args.kwargs['content'])
