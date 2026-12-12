import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
from lafamily.storage.database import Store
from lafamily.modules.events.ui import ReportView
from lafamily.modules.events.models import Draft
from lafamily.errors import UserError

class SignupTests(unittest.IsolatedAsyncioTestCase):
    async def test_signup_immediately_joins_roster_and_duplicate_is_ignored(self):
        draft = Draft('1', '2', '3', 1, 'МП', 5, '2026-10-28T10:00:00+00:00')
        store = Store(':memory:')
        self.addCleanup(store.close)
        view = ReportView(SimpleNamespace(views={}, store=store), draft)
        self.addCleanup(view.finish)
        interaction = SimpleNamespace(guild_id=1, guild=SimpleNamespace(), permissions=discord.Permissions.none(), user=SimpleNamespace(id=4, bot=False),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
        async with view.lock:
            joining = asyncio.create_task(view.join.callback(interaction))
            await asyncio.sleep(0)
            interaction.response.defer.assert_awaited_once()
            self.assertFalse(joining.done())
        await joining
        self.assertEqual(view.pending, [])
        self.assertEqual(draft.members, ['4'])
        self.assertFalse(view.confirm.disabled)
        await view.join.callback(interaction)
        self.assertEqual(view.pending, [])
        interaction.followup.send.assert_awaited_once()
        with self.assertRaises(UserError):
            await view.validate(interaction)
        view.finish()
        with self.assertRaises(UserError):
            await view.join.callback(interaction)


    async def test_23_signups_cannot_be_silently_saved_as_13(self):
        draft = Draft('1', '2', '3', 1, 'МП', 5, '2026-10-28T10:00:00+00:00')
        draft.members = [str(100+i) for i in range(13)]
        service = SimpleNamespace(views={}, confirm=AsyncMock(return_value='Сохранено'), store=None)
        view = ReportView(service, draft)
        self.addCleanup(view.finish)
        view.pending = [str(200+i) for i in range(10)]
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock())
        view.validate = AsyncMock()
        with self.assertRaises(UserError):
            await view.dispatch('confirm', interaction)
        service.confirm.assert_not_awaited()
        self.assertEqual(len(view.pending) + len(draft.members), 23)
        draft.members.extend(view.pending)
        view.pending = []
        await view.dispatch('confirm', interaction)
        service.confirm.assert_awaited_once()
        self.assertEqual(len(draft.members), 23)


    async def test_voice_channel_required_for_signup_and_outsider_gets_link(self):
        draft = Draft('1', '2', '3', 1, 'МП', 5, '2026-10-28T10:00:00+00:00', voice_channel_id='55')
        view = ReportView(SimpleNamespace(views={}), draft)
        self.addCleanup(view.finish)
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=4, bot=False, voice=None),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
        await view.join.callback(interaction)
        self.assertEqual(draft.members, [])
        self.assertIn('https://discord.com/channels/1/55', interaction.followup.send.call_args.args[0])
        self.assertEqual(interaction.followup.send.call_args.kwargs['allowed_mentions'].users, [interaction.user])
        interaction.user.voice = SimpleNamespace(channel=SimpleNamespace(id=55))
        await view.join.callback(interaction)
        self.assertEqual(draft.members, ['4'])

    async def test_self_withdraw_from_full_featured_draft_and_component_budget(self):
        draft = Draft('1', '199', '3', 1, 'МП', 5, '2026-10-28T10:00:00+00:00',
                      members=[str(n) for n in range(2, 102)], voice_channel_id='55',
                      win_enabled=True, available_win_bonus=2, available_mvp_bonus=3,
                      mvp_id='2', mvp_bonus=3)
        store = Store(':memory:')
        self.addCleanup(store.close)
        view = ReportView(SimpleNamespace(views={}, store=store), draft)
        self.addCleanup(view.finish)
        for page in range((len(draft.members) + view.PAGE_SIZE - 1) // view.PAGE_SIZE):
            view.page = page
            view.payload()
            # discord.py counts sections, text displays and accessories along with action rows.
            self.assertLessEqual(view.total_children_count, 40)
            self.assertIn(view.leave, list(view.walk_children()))
        self.assertEqual(view.leave.style, discord.ButtonStyle.danger)
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=2, bot=False, voice=None),
            response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock(),
            followup=SimpleNamespace(send=AsyncMock()))
        view.page = 0
        view.payload()
        public_text = next(item.content for item in view.children if isinstance(item, discord.ui.TextDisplay))
        self.assertIn('для снятия своей заявки — «Выйти»', public_text)
        row = next(item for item in view.children if isinstance(item, discord.ui.Section))
        self.assertEqual(row.accessory.label, 'Организатор / админ')
        self.assertEqual(str(row.accessory.emoji), '❌')
        interaction.guild = SimpleNamespace()
        interaction.permissions = discord.Permissions.none()
        with self.assertRaisesRegex(UserError, 'организатора или руководства.+«Выйти»'):
            await row.accessory.callback(interaction)
        self.assertIn('2', draft.members)
        interaction.edit_original_response.assert_not_awaited()

        await view.leave.callback(interaction)
        self.assertEqual(draft.members, [str(n) for n in range(3, 102)])
        self.assertEqual((draft.mvp_id, draft.mvp_bonus), (None, 0))
        await view.leave.callback(interaction)
        interaction.edit_original_response.assert_awaited_once()
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        interaction.guild_id = 9
        with self.assertRaises(UserError):
            await view.leave.callback(interaction)
