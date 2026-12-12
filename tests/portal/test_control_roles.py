import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord

from lafamily.portal.control_common import ControlContext
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.onboarding import OnboardingService
from lafamily.portal.portal_control import PortalControl

GUILD = '111111111111111111'
CHANNEL = '222222222222222222'
ROLE = '333333333333333333'
APPLICANT = '444444444444444444'
ACTOR = '555555555555555555'
MESSAGE = '666666666666666666'
ENTRY = '777777777777777777'


class RoleControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.store.configure_onboarding(GUILD, ENTRY, CHANNEL, ROLE)
        self.store.save_onboarding_request(MESSAGE, GUILD, APPLICANT, ROLE, 'Test Person', '123', CHANNEL)
        self.actor = SimpleNamespace(id=int(ACTOR), display_name='Проверяющий', top_role=2,
                                     guild_permissions=discord.Permissions.none())
        bot = SimpleNamespace(id=9, top_role=10, guild_permissions=discord.Permissions.all())
        self.guild = SimpleNamespace(id=int(GUILD), me=bot, name='Family', owner_id=99)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild, self.channel.name = int(CHANNEL), self.guild, 'проверка'
        self.access = discord.Permissions.all()
        self.channel.permissions_for.side_effect = lambda who: self.access if who is self.actor else discord.Permissions.all()
        self.guild.text_channels = [self.channel]
        self.guild.get_channel = lambda cid: next((c for c in self.guild.text_channels if c.id == cid), None)
        self.guild.fetch_channel = AsyncMock(side_effect=self.guild.get_channel)
        self.service = OnboardingService(self.store)
        client = SimpleNamespace(store=self.store, backups=SimpleNamespace(restoring=False),
                                 onboarding=self.service, user=bot)
        self.ctx = ControlContext(client, self.guild, self.actor, 'organizer', GUILD, ACTOR)

        self.member = SimpleNamespace(id=int(APPLICANT), top_role=1, edit=AsyncMock(), add_roles=AsyncMock(),
                                      send=AsyncMock())
        self.guild.fetch_member = AsyncMock()
        client.config = SimpleNamespace(guild_id=GUILD)
        client.is_ready = lambda: True
        client.get_guild = lambda gid: self.guild
        self.actor.guild, self.actor.bot = self.guild, False
        self.actor.roles = [SimpleNamespace(id=10)]
        self.store.configure(GUILD, ACTOR, CHANNEL, ['10'], ['11'])
        self.guild.fetch_member.side_effect = lambda uid: self.actor if uid == int(ACTOR) else self.member
        self.role = MagicMock(spec=discord.Role)
        self.role.id, self.role.guild, self.role.managed = int(ROLE), self.guild, False
        self.role.is_default.return_value = False
        self.role.permissions = discord.Permissions.none()
        self.role.__ge__.return_value = False
        self.guild.get_role = lambda rid: self.role if self.role.id == rid else None
        self.message = SimpleNamespace(id=int(MESSAGE), channel=self.channel, author=bot, edit=AsyncMock())
        self.channel.fetch_message = AsyncMock(return_value=self.message)

    async def command(self, action='read', revision='', **params):
        from lafamily.portal.control_roles import dispatch
        return await dispatch(self.ctx, dict(section='roles', action=action, params=params, revision=revision,
                                             expiresAt='2099-12-01T00:00:00Z'))

    async def panel(self):
        return (await self.command())['panel']

    async def test_only_linked_reviews_in_visible_channels_and_this_guild(self):
        self.store.save_onboarding_request('10', '99', APPLICANT, ROLE, 'Other Guild', '123', CHANNEL)
        self.store.save_onboarding_request('11', GUILD, APPLICANT, ROLE, 'Hidden Person', '123', '88')
        self.store.save_onboarding_request('12', GUILD, APPLICANT, ROLE, 'Legacy Person', '123')
        self.store.save_onboarding_request('pending:13', GUILD, APPLICANT, ROLE, 'Pending Person', '123', CHANNEL)
        panel = await self.panel()
        self.assertIn('Test Person', str(panel['rows']))
        self.assertNotIn(ENTRY, str(panel))
        for hidden in ('Hidden Person', 'Other Guild', 'Legacy Person', 'Pending Person'):
            self.assertNotIn(hidden, str(panel))
        self.assertEqual({'approve', 'reject'}, {f['action'] for f in panel['forms']})
        self.assertEqual(panel, await self.panel())
        for permission in ('read_message_history', 'view_channel'):
            setattr(self.access, permission, False)
            denied = await self.panel()
            self.assertNotIn(APPLICANT, str(denied))
            self.assertNotIn(MESSAGE, str(denied))
            self.assertEqual(denied['forms'], [])
            setattr(self.access, permission, True)
        self.ctx = replace(self.ctx, level='member')
        with self.assertRaises(UserError):
            await self.panel()

    async def test_approve_corrects_identity_and_repair_never_grants_twice(self):
        revision = (await self.panel())['revision']
        await self.command('approve', revision, message=MESSAGE, static='0042')
        self.assertEqual('Test Person | 0042', self.member.edit.await_args.kwargs['nick'])
        self.assertEqual(self.role, self.member.add_roles.await_args.args[0])
        self.assertIn('0042', self.member.send.await_args.args[0])
        self.assertEqual(self.message.edit.await_args.kwargs['embed'].footer.text, 'Утвердил: Проверяющий')
        with self.assertRaises(UserError):
            await self.command('approve', revision, message=MESSAGE)
        self.ctx.client.onboarding = OnboardingService(self.store)
        updated = await self.panel()
        self.assertIn('Утверждена', str(updated['rows']))
        self.assertIn('0042', str(updated['rows']))
        await self.command('repair', updated['revision'], message=MESSAGE)
        self.assertEqual(self.message.edit.await_count, 2)
        self.member.add_roles.assert_awaited_once()
        self.member.send.assert_awaited_once()

    async def test_reject_and_repair_after_explicit_dm_failure(self):
        revision = (await self.panel())['revision']
        for reason in (' ', 'x' * 501):
            with self.assertRaises(UserError):
                await self.command('reject', revision, message=MESSAGE, reason=reason)
        self.member.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'denied')
        result = await self.command('reject', revision, message=MESSAGE, reason='Неверный ID')
        self.assertIn('не доставлено', result['message'])
        self.member.send.side_effect = None
        await self.command('repair', (await self.panel())['revision'], message=MESSAGE)
        self.assertEqual(self.member.send.await_count, 2)
        self.assertIn('Неверный ID', self.member.send.await_args.args[0])
        self.assertEqual('Отклонил: Проверяющий', self.message.edit.await_args.kwargs['embed'].footer.text)
        self.member.add_roles.assert_not_awaited()

    async def test_no_decision_when_discord_changed_or_identity_invalid(self):
        revision = (await self.panel())['revision']
        for params in (dict(message=MESSAGE, name='Invalid'), dict(message=MESSAGE, static='0'), dict(message='99')):
            with self.assertRaises(UserError):
                await self.command('approve', revision, **params)
        self.message.author = self.actor
        with self.assertRaises(UserError):
            await self.command('approve', revision, message=MESSAGE)
        self.message.author = self.guild.me
        self.member.top_role = self.guild.me.top_role
        with self.assertRaises(UserError):
            await self.command('approve', revision, message=MESSAGE)
        self.member.top_role = 1
        self.access.view_channel = False
        with self.assertRaises(UserError):
            await self.command('approve', revision, message=MESSAGE)
        self.access.view_channel = True
        self.store.reject_onboarding(MESSAGE, ACTOR, 'Уже проверена')
        with self.assertRaises(UserError):
            await self.command('approve', revision, message=MESSAGE)
        self.member.edit.assert_not_awaited()
        self.member.send.assert_not_awaited()

    async def test_cannot_grant_higher_or_more_privileged_role(self):
        for level in ('organizer', 'manager'):
            self.ctx = replace(self.ctx, level=level)
            self.actor.roles = [SimpleNamespace(id=11 if level == 'manager' else 10)]
            self.role.__ge__.side_effect = lambda other: other == self.actor.top_role
            with self.assertRaisesRegex(UserError, 'ниже вашей'):
                await self.command('approve', (await self.panel())['revision'], message=MESSAGE)
            self.role.__ge__.side_effect = None
            self.role.permissions = discord.Permissions(manage_roles=True)
            with self.assertRaisesRegex(UserError, 'которых у вас нет'):
                await self.command('approve', (await self.panel())['revision'], message=MESSAGE)
            self.role.permissions = discord.Permissions.none()
        self.member.edit.assert_not_awaited()

    async def test_configure_checks_manager_authority_and_only_switches_after_publication(self):
        entry = MagicMock(spec=discord.TextChannel)
        entry.id, entry.name, entry.guild = int(ENTRY), 'форма', self.guild
        entry.permissions_for.return_value = discord.Permissions.all()
        entry.send = AsyncMock()
        self.guild.text_channels.append(entry)
        self.store.configure_onboarding(GUILD, CHANNEL, CHANNEL, ROLE)
        params = dict(entry=ENTRY, review=CHANNEL, role=ROLE)
        with self.assertRaises(UserError):
            await self.command('configure', (await self.panel())['revision'], **params)
        self.ctx = replace(self.ctx, level='manager')
        self.actor.roles = [SimpleNamespace(id=11)]
        current = await self.panel()
        self.assertIn('configure', {f['action'] for f in current['forms']})
        self.role.permissions = discord.Permissions(administrator=True)
        with self.assertRaises(UserError):
            await self.command('configure', (await self.panel())['revision'], **params)
        self.role.permissions = discord.Permissions.none()
        self.access.view_channel = False
        denied = await self.panel()
        self.assertNotIn(CHANNEL, str(denied))
        with self.assertRaises(UserError):
            await self.command('configure', denied['revision'], **params)
        self.access.view_channel = True
        entry.permissions_for.side_effect = lambda who: self.access if who is self.actor else discord.Permissions.all()
        self.access.send_messages = False
        with self.assertRaises(UserError):
            await self.command('configure', (await self.panel())['revision'], **params)
        self.access.send_messages = True
        entry.send.assert_not_awaited()
        entry.send.side_effect = OSError('connection lost')
        with self.assertRaises(OSError):
            await self.command('configure', current['revision'], **params)
        self.assertEqual(self.store.onboarding_settings(GUILD)['entry_id'], CHANNEL)
        entry.send.side_effect = None
        await self.command('configure', current['revision'], **params)
        self.assertTrue(entry.send.await_args.kwargs['view'].is_persistent())
        self.assertEqual(self.store.onboarding_settings(GUILD)['entry_id'], ENTRY)

    async def test_control_rechecks_channel_before_returning_panel_and_deduplicates_writes(self):
        client = self.ctx.client
        transport = PortalControl(client, 'https://family.invalid', 'test')
        read = dict(id=str(uuid4()), section='roles', action='read', params={}, actorDiscordId=ACTOR,
                    revision='', expiresAt='2099-12-01T00:00:00Z')
        await transport.command(read)
        result, = await transport.results()
        self.assertEqual('success', result['status'])
        self.assertIn(APPLICANT, str(result['panel']['rows']))
        self.access.view_channel = False
        denied, = await transport.results()
        self.assertEqual('failed', denied['status'])
        self.assertNotIn('panel', denied)
        self.access.view_channel = True
        self.store.portal_control_ack(GUILD, [read['id']])
        approve = dict(read, id=str(uuid4()), action='approve', revision=result['panel']['revision'],
                       params=dict(message=MESSAGE, name='', static=''))
        await transport.command(approve)
        await transport.command(approve)
        receipt, = await transport.results()
        self.assertEqual('success', receipt['status'])
        self.member.add_roles.assert_awaited_once()
        self.member.send.assert_awaited_once()

    async def test_applicant_left_server_before_approval(self):
        def fetch(uid):
            if uid == int(ACTOR):
                return self.actor
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'left')
        self.guild.fetch_member.side_effect = fetch
        with self.assertRaises(UserError):
            await self.command('approve', (await self.panel())['revision'], message=MESSAGE)
        self.member.edit.assert_not_awaited()
        self.assertIn('Ожидает проверки', str((await self.panel())['rows']))

    async def test_access_revoked_while_fetching_applicant_blocks_all_effects(self):
        for revoke in ('role', 'settings', 'ready', 'channel'):
            with self.subTest(revoke=revoke):
                self.actor.roles = [SimpleNamespace(id=10)]
                self.store.configure(GUILD, ACTOR, CHANNEL, ['10'], ['11'])
                self.ctx.client.is_ready = lambda: True
                self.access.view_channel = True
                def fetch(uid):
                    if uid == int(ACTOR):
                        return self.actor
                    if revoke == 'role':
                        self.actor.roles = []
                    elif revoke == 'settings':
                        self.store.configure(GUILD, ACTOR, CHANNEL, ['12'], ['11'])
                    elif revoke == 'ready':
                        self.ctx.client.is_ready = lambda: False
                    else:
                        self.access.view_channel = False
                    return self.member
                self.guild.fetch_member.side_effect = fetch
                with self.assertRaises(UserError):
                    await self.command('approve', (await self.panel())['revision'], message=MESSAGE)
                self.member.edit.assert_not_awaited()
                self.member.add_roles.assert_not_awaited()
                self.member.send.assert_not_awaited()
                self.assertEqual(self.store.onboarding_request(MESSAGE)['approved'], 0)
