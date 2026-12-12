import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from lafamily.portal.control_common import ControlContext
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.announcements import AnnouncementService

GUILD = '111111111111111111'
CHANNEL = '222222222222222222'
ROLE = '333333333333333333'
ACTOR = '444444444444444444'
START = datetime(2026, 11, 2, 17, tzinfo=UTC)  # понедельник, 20:00 МСК


class AnnouncementControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.actor = SimpleNamespace(id=int(ACTOR), guild_permissions=discord.Permissions.all())
        self.guild = SimpleNamespace(id=int(GUILD), me=object())
        self.role = MagicMock(spec=discord.Role)
        self.role.id, self.role.guild, self.role.mentionable = int(ROLE), self.guild, True
        self.role.mention = f'<@&{ROLE}>'
        self.role.is_default.return_value = False
        self.guild.get_role = lambda rid: self.role if self.role.id == rid else None
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild, self.channel.name = int(CHANNEL), self.guild, 'новости'
        self.access, self.bot = discord.Permissions.all(), discord.Permissions.all()
        self.channel.permissions_for.side_effect = lambda who: self.access if who is self.actor else self.bot
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=9))
        self.guild.get_channel = lambda cid: self.channel if self.channel.id == cid else None
        self.guild.fetch_channel = AsyncMock(side_effect=self.guild.get_channel)
        client = SimpleNamespace(store=self.store, backups=SimpleNamespace(restoring=False),
                                 fetch_channel=self.guild.fetch_channel, is_ready=lambda: True)
        self.actor.bot, self.actor.guild, self.actor.roles = False, self.guild, []
        self.guild.fetch_member = AsyncMock(return_value=self.actor)
        client.get_guild = lambda gid: self.guild
        client.announcements = AnnouncementService(client, self.store, int(GUILD))
        self.service = client.announcements
        self.addAsyncCleanup(self.service.close)
        self.ctx = ControlContext(client, self.guild, self.actor, 'admin', GUILD, ACTOR)
        self.template = dict(name='Сбор', body='Встреча @everyone', channel=CHANNEL, role=ROLE)

    async def command(self, action='read', revision=None, **params):
        from lafamily.portal.control_announcements import dispatch
        if action != 'read' and revision is None:
            revision = (await self.panel())['revision']
        return await dispatch(self.ctx, dict(id=str(uuid4()), section='announcements', action=action,
                                             params=params, revision=revision or '', expiresAt='2099-12-01T00:00:00Z'))

    async def panel(self):
        return (await self.command())['panel']

    async def test_admin_only_and_visible_destinations_only(self):
        self.store.save_announcement_template('88', 'Другой сервер', CHANNEL, ROLE, 'нет')
        self.store.save_announcement_template(GUILD, 'Скрытый канал', '99', ROLE, 'нет')
        self.store.save_announcement_template(GUILD, 'Сбор', CHANNEL, ROLE, 'Объявление')
        current = await self.panel()
        self.assertIn('Объявление', str(current['rows']))
        self.assertNotIn('Скрытый канал', str(current))
        self.assertNotIn('Другой сервер', str(current))
        self.access.view_channel = False
        self.assertNotIn('Сбор', str(await self.panel()))
        self.access.view_channel = True
        for level in ('manager', 'organizer'):
            self.ctx = replace(self.ctx, level=level)
            with self.assertRaises(UserError):
                await self.panel()
            with self.assertRaises(UserError):
                await self.command('template', current['revision'], **self.template)

    async def test_template_preserves_then_clears_image_and_checks_latest_revision(self):
        number = self.store.save_announcement_template(GUILD, 'Сбор', CHANNEL, ROLE, 'Старый текст', 'image')
        await self.command('storage', channel=CHANNEL)
        self.assertEqual(self.store.announcement_storage(GUILD)['channel_id'], CHANNEL)
        old = await self.panel()
        self.assertEqual(old, await self.panel())
        await self.command('template', **self.template)
        saved = self.store.announcement_template(GUILD, number)
        self.assertEqual((saved['body'], saved['image_ref']), ('Встреча @everyone', 'image'))
        with self.assertRaises(UserError):
            await self.command('template', old['revision'], **self.template, image='clear')
        await self.command('template', **self.template, image='clear')
        self.assertIsNone(self.store.announcement_template(GUILD, number)['image_ref'])
        self.assertEqual(len(self.store.announcement_templates(GUILD)), 1)

    async def test_invalid_template_cannot_publish_or_overwrite_hidden_channel(self):
        number = self.store.save_announcement_template(GUILD, 'Сбор', '99', ROLE, 'Не менять')
        with self.assertRaises(UserError):
            await self.command('template', **self.template)
        self.assertEqual(self.store.announcement_template(GUILD, number)['body'], 'Не менять')
        self.template['name'] = 'Другой'
        for change in (dict(name='x' * 81), dict(body=' '), dict(role='123'), dict(channel='123')):
            with self.assertRaises(UserError):
                await self.command('template', **(self.template | change))
        self.role.mentionable = self.bot.mention_everyone = False
        with self.assertRaises(UserError):
            await self.command('template', **self.template)
        self.bot.attach_files = False
        with self.assertRaises(UserError):
            await self.command('storage', channel=CHANNEL)
        self.assertIsNone(self.store.announcement_storage(GUILD))
        self.channel.send.assert_not_awaited()

    async def test_once_immediate_delivery_and_restart_do_not_duplicate_mentions(self):
        await self.command('template', **self.template)
        template = str(self.store.announcement_templates(GUILD)[0]['id'])
        current = await self.panel()
        self.assertIn('once', {f['action'] for f in current['forms']})
        with patch('lafamily.modules.announcements.datetime', wraps=datetime) as clock:
            clock.now.return_value = START - timedelta(minutes=5)
            response = await self.command('once', current['revision'], template=template, start='2026-11-02 20:00')
            self.assertIn('опубликован', response['message'])
            schedule, = self.store.announcement_schedules(GUILD)
            self.assertEqual(schedule['starts_at'], '2026-11-02T17:00:00.000Z')
            with self.assertRaises(UserError):
                await self.command('once', current['revision'], template=template, start='2026-11-02 20:00')
        await AnnouncementService(self.ctx.client, self.store, int(GUILD)).tick(START - timedelta(minutes=1))
        self.channel.send.assert_awaited_once()
        data = self.channel.send.await_args.kwargs
        self.assertIsNotNone(data['view'])
        self.assertEqual(data['allowed_mentions'].to_dict()['roles'], [int(ROLE)])
        self.assertNotIn('everyone', data['allowed_mentions'].to_dict().get('parse', []))

    async def test_weekly_uses_moscow_days_and_checks_template_before_scheduling(self):
        await self.command('template', **self.template)
        template = str(self.store.announcement_templates(GUILD)[0]['id'])
        params = dict(template=template, days='пн,ср', clock='20:00')
        for change in (dict(template='999'), dict(days='xyz'), dict(clock='26:70')):
            with self.assertRaises(UserError):
                await self.command('weekly', **(params | change))
        self.bot.send_messages = False
        with self.assertRaises(UserError):
            await self.command('weekly', **params)
        self.bot.send_messages = True
        self.assertEqual(self.store.announcement_schedules(GUILD), [])
        await self.command('weekly', **params)
        await self.service.tick(START - timedelta(minutes=15))
        self.channel.send.assert_awaited_once()
        number = str(self.store.announcement_schedules(GUILD)[0]['id'])
        await self.command('disable', schedule=number)
        await self.service.tick(START + timedelta(days=2, minutes=-15))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.store.announcement_schedules(GUILD, True), [])

    async def test_uncertain_immediate_attempt_reported_and_not_retried(self):
        await self.command('template', **self.template)
        template = str(self.store.announcement_templates(GUILD)[0]['id'])
        self.channel.send.side_effect = OSError('timeout')
        with patch('lafamily.modules.announcements.datetime', wraps=datetime) as clock:
            clock.now.return_value = START + timedelta(minutes=1)
            response = await self.command('once', template=template, start='2026-11-02 20:00')
        self.assertIn('не подтверждена', response['message'])
        number = self.store.announcement_schedules(GUILD)[0]['id']
        await self.service.tick(START, immediate_schedule=number)
        self.channel.send.assert_awaited_once()
        self.assertIsNone(self.channel.send.await_args.kwargs['view'])

    async def test_recurring_notice_edit_disable_and_conflict_with_discord(self):
        await self.command('notice', **self.template, days='пн,ср', clock='20:00')
        number = str(self.store.recurring_notices(GUILD)[0]['id'])
        current = await self.panel()
        self.assertIn('edit_notice', {f['action'] for f in current['forms']})
        # Редактирование из Discord делает открытую панель неактуальной.
        saved = self.store.recurring_notice(GUILD, int(number))
        self.store.save_recurring_notice(GUILD, 'discord', dict(saved, body='Из Discord'))
        with self.assertRaises(UserError):
            await self.command('edit_notice', current['revision'], notice=number, body='Устарело')
        await self.command('edit_notice', notice=number, clock='20:05')
        await self.service.tick(START)
        self.channel.send.assert_not_awaited()
        await self.service.tick(START + timedelta(minutes=5))
        self.channel.send.assert_awaited_once()
        data = self.channel.send.await_args.kwargs
        self.assertEqual('Из Discord', data['embed'].description)
        self.assertEqual([int(ROLE)], data['allowed_mentions'].to_dict()['roles'])
        self.bot.send_messages = False
        await self.command('edit_notice', notice=number, enabled='no')
        self.assertEqual([], self.store.recurring_notices(GUILD, True))
        with self.assertRaises(UserError):
            await self.command('edit_notice', notice=number, enabled='yes')
        self.bot.send_messages = True
        await self.command('edit_notice', notice=number, enabled='yes')
        await self.service.tick(START + timedelta(minutes=6))
        self.channel.send.assert_awaited_once()

    async def test_admin_revoked_during_lock_or_channel_lookup(self):
        revision = (await self.panel())['revision']
        revoked = SimpleNamespace(id=int(ACTOR), bot=False, guild=self.guild, roles=[],
                                  guild_permissions=discord.Permissions.none())
        async with self.service.lock:
            pending = asyncio.create_task(self.command('template', revision, **self.template))
            await asyncio.sleep(0)
            self.guild.fetch_member.return_value = revoked
        with self.assertRaises(UserError):
            await pending
        self.guild.fetch_member.return_value = self.actor
        def lookup(cid):
            self.guild.fetch_member.return_value = revoked
            return self.channel
        self.guild.fetch_channel.side_effect = lookup
        with self.assertRaises(UserError):
            await self.command('template', revision, **self.template)
        self.assertEqual([], self.store.announcement_templates(GUILD))
