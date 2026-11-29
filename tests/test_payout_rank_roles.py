import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from lafamily.errors import UserError
from lafamily.modules.events.payout_rank_roles import complete_ranked_payout


GUILD, ADMIN = 100, 200
SHEET = {'id': 1, 'revision': 3}


class FakeStore:
    def __init__(self):
        self.jobs = {}
        self.transitions = []
        self.finished = []

    def transition_payout(self, guild_id, actor_id, number, state, revision):
        self.transitions.append((guild_id, actor_id, number, state, revision))
        return {'id': number, 'state': state}

    def pending_payout_rank_sync(self, guild_id, number):
        return [dict(user_id=user_id, rank=rank) for user_id, rank in self.jobs.get(number, {}).items()]

    def finish_payout_rank_sync(self, guild_id, number, user_id, outcome):
        self.finished.append((guild_id, number, user_id, outcome))
        del self.jobs[number][user_id]


class PayoutRankRoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = FakeStore()
        self.members = {}
        self.guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(
            guild_permissions=discord.Permissions(manage_roles=True),
        ), fetch_member=AsyncMock(side_effect=self.fetch_member))
        self.role5 = self.role(501, '(5) Боец')
        self.role6 = self.role(601, '(6) Капитан')
        self.other = self.role(801, 'Доступ к чату')
        self.senior = self.role(901, '(9) Заместитель')
        self.guild.roles = [self.role5, self.role6, self.other, self.senior]
        self.request = SimpleNamespace(
            guild=self.guild, guild_id=GUILD, user=SimpleNamespace(id=ADMIN, bot=False),
            permissions=discord.Permissions(administrator=True),
            client=SimpleNamespace(config=SimpleNamespace(guild_id=GUILD), backups=SimpleNamespace(restoring=False)),
        )
        self.actions = []

    def role(self, number, name, *, assignable=True, **permissions):
        return SimpleNamespace(id=number, name=name, guild=self.guild,
                               permissions=discord.Permissions(**permissions),
                               is_assignable=Mock(return_value=assignable))

    def player(self, user_id, roles, *, bot=False):
        member = SimpleNamespace(id=user_id, guild=self.guild, bot=bot, roles=list(roles))

        async def add(role, *, reason, atomic):
            self.assertTrue(atomic)
            self.assertIn('Ведомость премий #', reason)
            self.actions.append((user_id, 'add', role.id))
            member.roles.append(role)

        async def remove(role, *, reason, atomic):
            self.assertTrue(atomic)
            self.assertIn('Ведомость премий #', reason)
            self.actions.append((user_id, 'remove', role.id))
            member.roles.remove(role)

        member.add_roles = AsyncMock(side_effect=add)
        member.remove_roles = AsyncMock(side_effect=remove)
        self.members[user_id] = member
        return member

    async def fetch_member(self, user_id):
        if user_id not in self.members:
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), {'code': 10007})
        return self.members[user_id]

    async def test_swaps_roles_assigns_when_missing_and_skips_senior_or_gone(self):
        promote = self.player(11, [self.role5, self.other])
        demote = self.player(12, [self.role6])
        new_member = self.player(13, [self.other])
        senior = self.player(14, [self.senior, self.role5])
        both = self.player(15, [self.role5, self.role6, self.other])
        bot = self.player(16, [self.role5], bot=True)
        self.store.jobs[1] = {'11': 6, '12': 5, '13': 6, '14': 6, '15': 6, '16': 6, '17': 6}

        updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)

        self.assertEqual(updated['state'], 'paid')
        self.assertIn('Роли сверены: 4. Пропущено: 3.', summary)
        self.assertEqual(self.store.transitions, [(str(GUILD), str(ADMIN), 1, 'paid', 3)])
        self.assertEqual(self.actions, [(11, 'add', 601), (11, 'remove', 501), (12, 'add', 501),
                                        (12, 'remove', 601), (13, 'add', 601), (15, 'remove', 501)])
        self.assertEqual(promote.roles, [self.other, self.role6])
        self.assertEqual(demote.roles, [self.role5])
        self.assertEqual(new_member.roles, [self.other, self.role6])
        self.assertEqual(both.roles, [self.role6, self.other])
        self.assertEqual(senior.roles, [self.senior, self.role5])
        self.assertEqual(bot.roles, [self.role5])
        self.assertFalse(self.store.jobs[1])

    async def test_retry_reconciles_both_roles_after_lost_response(self):
        player = self.player(11, [self.role5])
        self.store.jobs[1] = {'11': 6}
        add = player.add_roles.side_effect

        async def accepted_then_unavailable(*args, **kwargs):
            await add(*args, **kwargs)
            raise OSError('response lost')

        player.add_roles.side_effect = accepted_then_unavailable
        updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertEqual(updated['state'], 'paid')
        self.assertIn('Осталось обработать ролей: 1', summary)
        self.assertEqual(self.store.jobs[1], {'11': 6})
        player.remove_roles.assert_not_awaited()
        self.assertIn(self.role5, player.roles)

        _, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertIn('Роли сверены: 1', summary)
        self.assertEqual(player.roles, [self.role6])
        player.add_roles.assert_awaited_once()
        player.remove_roles.assert_awaited_once()
        self.assertEqual(self.store.finished, [(str(GUILD), 1, '11', 'applied')])

    async def test_missing_duplicate_unassignable_or_privileged_roles_leave_jobs_pending(self):
        player = self.player(11, [self.role5])
        self.store.jobs[1] = {'11': 6}
        for roles in ([self.role5], [self.role5, self.role6, self.role(999, '(6) Капитан')],
                      [self.role5, self.role(999, '(6) Капитан', assignable=False)],
                      [self.role5, self.role(999, '(6) Капитан', manage_roles=True)]):
            with self.subTest(roles=roles):
                self.guild.roles = roles
                updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)
                self.assertEqual(updated['state'], 'paid')
                self.assertIn('Осталось обработать ролей: 1', summary)
                self.assertIn('«(6) Капитан»', summary)

        self.guild.roles = [self.role5, self.role6]
        self.guild.me.guild_permissions = discord.Permissions.none()
        _, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertIn('Управлять ролями', summary)
        self.guild.fetch_member.assert_not_awaited()
        player.add_roles.assert_not_awaited()
        self.assertEqual(self.store.jobs[1], {'11': 6})

    async def test_no_pending_jobs_does_not_resolve_roles_or_call_discord(self):
        self.guild.roles = []
        updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertEqual(updated['state'], 'paid')
        self.assertEqual(summary, '')
        self.guild.fetch_member.assert_not_awaited()

    async def test_role_renamed_during_add_is_preserved(self):
        player = self.player(11, [self.role5])
        self.store.jobs[1] = {'11': 6}
        add = player.add_roles.side_effect

        async def add_and_rename(*args, **kwargs):
            await add(*args, **kwargs)
            self.role5.name = 'Другая роль'
            self.guild.roles.append(self.role(502, '(5) Боец'))

        player.add_roles.side_effect = add_and_rename
        updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertEqual(updated['state'], 'paid')
        self.assertIn('Ранговые роли изменились', summary)
        self.assertEqual(self.store.jobs[1], {'11': 6})
        player.remove_roles.assert_not_awaited()

        await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertEqual(player.roles, [self.role5, self.role6])
        self.assertFalse(self.store.jobs[1])

    async def test_restore_after_paid_before_pending_preserves_paid_response(self):
        def pause_queue(guild_id, number):
            self.request.client.backups.restoring = True
            raise UserError('База приостановлена.')

        self.store.pending_payout_rank_sync = pause_queue
        updated, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertEqual(updated['state'], 'paid')
        self.assertIn('Синхронизация ролей отложена', summary)
        self.guild.fetch_member.assert_not_awaited()

    async def test_status_handler_denies_non_admin_other_guild_or_restore(self):
        self.request.permissions = discord.Permissions.none()
        with self.assertRaises(UserError):
            await complete_ranked_payout(self.request, self.store, SHEET)
        self.request.permissions = discord.Permissions(administrator=True)
        self.request.client.config.guild_id += 1
        with self.assertRaises(UserError):
            await complete_ranked_payout(self.request, self.store, SHEET)
        self.request.client.config.guild_id = GUILD
        self.request.client.backups.restoring = True
        with self.assertRaises(UserError):
            await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertFalse(self.store.transitions)
        self.guild.fetch_member.assert_not_awaited()

    async def test_member_timeout_leaves_roles_pending(self):
        self.store.jobs[1] = {'11': 6}

        async def delayed_fetch(user_id):
            await asyncio.sleep(0)

        self.guild.fetch_member.side_effect = delayed_fetch
        with patch('lafamily.modules.events.payout_rank_roles._MEMBER_TIMEOUT', 0):
            _, summary = await complete_ranked_payout(self.request, self.store, SHEET)
        self.assertIn('Discord не ответил вовремя', summary)
        self.assertEqual(self.store.jobs[1], {'11': 6})

    async def test_concurrent_paid_confirmations_share_guild_lock(self):
        member = self.player(11, [self.role5])
        self.store.jobs = {1: {'11': 6}, 2: {'11': 5}}
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_fetch(user_id):
            entered.set()
            await release.wait()
            return self.members[user_id]

        self.guild.fetch_member.side_effect = delayed_fetch
        first = asyncio.create_task(complete_ranked_payout(self.request, self.store, SHEET))
        await entered.wait()
        second = asyncio.create_task(complete_ranked_payout(self.request, self.store, {'id': 2, 'revision': 3}))
        await asyncio.sleep(0)
        self.assertEqual([transition[2] for transition in self.store.transitions], [1])
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual([transition[2] for transition in self.store.transitions], [1, 2])
        self.assertEqual(member.roles, [self.role5])
