"""Путь от команды портала до баллов и карточек Discord на временной SQLite."""
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import discord

from lafamily.storage.database import Store
from lafamily.modules.events.service import EventService
from lafamily.modules.events.time import week_range
from lafamily.portal.portal_control import PortalControl

GUILD, ACTOR, CHANNEL, PLAYER, OTHER, ROLE = [str(n) * 18 for n in range(1, 7)]


class EventControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.store.configure(GUILD, ACTOR, CHANNEL, ROLE, ACTOR)
        self.guild = Mock(id=int(GUILD), roles=[])
        self.guild.me.guild_permissions = discord.Permissions.none()
        self.channel = Mock(spec=discord.TextChannel, id=int(CHANNEL), guild=self.guild)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(side_effect=self.send)
        self.channel.history = self.history
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.guild.get_channel_or_thread.return_value = self.channel
        self.guild.fetch_member = AsyncMock(side_effect=self.fetch_member)
        self.actor_level = 'admin'
        self.client = Mock(config=SimpleNamespace(guild_id=int(GUILD)), store=self.store,
                           user=SimpleNamespace(id=12), backups=SimpleNamespace(restoring=False))
        self.client.events = EventService(self.store)
        self.client.get_guild.return_value = self.guild
        self.control = PortalControl(self.client, 'https://family.invalid', 'unit-secret')
        self.session = MagicMock()
        self.sent = {}
        self.channel.get_partial_message.side_effect = self.sent.__getitem__

    async def fetch_member(self, key):
        roles = {'manager': [int(ACTOR)], 'organizer': [int(ROLE)]}.get(self.actor_level, [])
        return SimpleNamespace(id=key, bot=False, guild=self.guild,
                               roles=[SimpleNamespace(id=role) for role in roles],
                               guild_permissions=discord.Permissions(administrator=self.actor_level == 'admin'))

    async def history(self, limit, after=None):
        for message in list(self.sent.values())[:limit]:
            if after is None or message.id > after.id:
                yield message

    async def send(self, *args, **kwargs):
        message = SimpleNamespace(id=int(CHANNEL) + len(self.sent) + 1, channel=self.channel,
                                  author=self.client.user, embeds=kwargs.get('embeds', [kwargs.get('embed')]),
                                  components=[], edit=AsyncMock())
        self.sent[message.id] = message
        return message

    async def request(self, section='reports', action='read', *, revision='', command_id=None, **params):
        cmd = dict(id=command_id or str(uuid4()), section=section, action=action, params=params,
                   revision=revision, actorDiscordId=ACTOR, expiresAt='2099-01-01T00:00:00Z')
        response = self.session.post.return_value.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(side_effect=[
            dict(version=1, ack=[], commands=[cmd]),
            dict(version=1, ack=[cmd['id']], commands=[]),
        ])
        await self.control.exchange(self.session)
        await self.control.exchange(self.session)
        result, = self.session.post.call_args.kwargs['json']['results']
        return result

    async def read(self, section='reports'):
        result = await self.request(section)
        self.assertEqual(result['status'], 'success', result)
        return result['panel']

    async def write(self, action, section='reports', *, status='success', **params):
        current = await self.read(section)
        result = await self.request(section, action, revision=current['revision'], **params)
        self.assertEqual(result['status'], status, result)
        return result

    async def create(self):
        await self.write('set_type', name='Сбор', points='10', win='3', mvp='4')
        kind, = self.store.types(GUILD)
        params = dict(kind=str(kind['id']), members=f'{PLAYER}, {OTHER}', mvp=PLAYER, outcome='win')
        cmd = str(uuid4())
        revision = (await self.read())['revision']
        result = await self.request('reports', 'create_report', revision=revision, command_id=cmd, **params)
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(await self.request('reports', 'create_report', revision=revision, command_id=cmd,
                                            **params), result)
        return params

    async def test_report_publication_edit_cancellation_and_no_double_points(self):
        self.actor_level = 'organizer'
        params = await self.create()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([r['points'] for r in self.store.statistics(GUILD, week_range())], [17, 13])
        await self.write('create_report', **params, status='failed')
        forms = {f['action'] for f in (await self.read())['forms']}
        self.assertFalse(forms & {'cancel_report', 'edit_report', 'disable_type'})
        self.actor_level = 'admin'
        await self.write('edit_report', number='1', points='2', remove=PLAYER)
        report = self.store.report(GUILD, 1)
        self.assertEqual((report['members'], report['points'], report['mvp_id']), ([OTHER], 5, None))
        self.actor_level = 'manager'
        await self.write('cancel_report', number='1', reason='Ошибка')
        self.assertEqual(self.store.statistics(GUILD, week_range()), [])
        self.assertEqual(next(iter(self.sent.values())).edit.await_count, 2)
        await self.write('disable_type', kind=params['kind'])
        self.assertEqual(self.store.types(GUILD), [])

    async def test_overlapping_reports_at_thirty_minutes_require_correct_confirmation(self):
        kind = self.store.set_type(GUILD, ACTOR, "Сбор", 10)
        params = dict(kind=str(kind["id"]), members=PLAYER)
        self.actor_level = "organizer"
        with patch("lafamily.modules.events.time.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 3, 12, tzinfo=UTC)
            await self.write("create_report", kind=params["kind"], members=f"{PLAYER}, {OTHER}",
                             date="2026-11-02 20:00")
            for value in ("", "2"):
                await self.write("create_report", **params, date="2026-11-02 20:30",
                                 duplicates=value, status="failed")
            self.assertEqual(len(self.sent), 1)
            await self.write("create_report", **params, date="2026-11-02 20:30", duplicates="1")
            await self.write("create_report", **params, date="2026-11-02 21:01")
        rows = self.store.statistics(GUILD, ("2026-11-01T21:00:00.000Z", "2026-11-08T21:00:00.000Z"))
        self.assertEqual({r["user_id"]: r["points"] for r in rows}, {PLAYER: 30, OTHER: 10})
        self.assertEqual(len(self.sent), 3)

    async def test_report_members_roles_servers_and_channel_visibility(self):
        await self.write('set_type', name='Сбор', points='10')
        kind, = self.store.types(GUILD)
        self.actor_level = 'organizer'
        denied = await self.request('payouts')
        self.assertEqual(denied['status'], 'failed')
        for change in (dict(id=int(OTHER)), dict(bot=True), dict(guild=Mock(id=int(OTHER)))):
            async def invalid(key):
                current = await self.fetch_member(key)
                if str(key) == PLAYER:
                    vars(current).update(change)
                return current

            self.guild.fetch_member.side_effect = invalid
            await self.write('create_report', kind=str(kind['id']), members=PLAYER, status='failed')
        self.guild.fetch_member.side_effect = self.fetch_member
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        await self.write('create_report', kind=str(kind['id']), members=PLAYER, status='failed')
        self.channel.permissions_for.return_value = discord.Permissions.none()
        self.assertEqual((await self.request())['status'], 'failed')
        self.assertEqual(self.store.statistics(GUILD, week_range()), [])
        self.assertFalse(self.sent)

    def during_publication_check(self, change):
        # Запрос записи читает панель для проверки формы и в обработчике.
        # Третья загрузка канала уже относится к исполнению после проверки ревизии.
        loaded = []

        async def fetch_channel(key):
            loaded.append(key)
            if len(loaded) == 3:
                change()
            return self.channel

        self.guild.fetch_channel.side_effect = fetch_channel

    async def test_changed_rate_during_publication_check_cannot_award_unconfirmed_points(self):
        kind = self.store.set_type(GUILD, ACTOR, 'Сбор', 10)
        revision = (await self.read())['revision']
        self.during_publication_check(lambda: self.store.set_type(GUILD, ACTOR, 'Сбор', 100))
        result = await self.request('reports', 'create_report', revision=revision, kind=str(kind['id']), members=PLAYER)
        self.assertEqual(self.store.event_type(GUILD, kind['id'])['points'], 100)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.store.statistics(GUILD, week_range()), [])
        self.assertFalse(self.sent)

    async def test_channel_switch_queued_before_report_insert_is_not_applied_to_old_panel(self):
        kind = self.store.set_type(GUILD, ACTOR, 'Сбор', 10)
        create = self.store.create_report

        def switch_channel(draft, **kwargs):
            self.store.configure(GUILD, ACTOR, OTHER, ROLE, ACTOR)
            return create(draft, **kwargs)

        self.store.create_report = switch_channel
        await self.write('create_report', kind=str(kind['id']), members=PLAYER, status='failed')
        self.assertEqual(self.store.settings(GUILD)['channel_id'], OTHER)
        self.assertEqual(self.store.statistics(GUILD, week_range()), [])
        self.assertFalse(self.sent)

    async def test_revoked_manager_cannot_cancel_while_discord_is_loading(self):
        await self.create()
        self.actor_level = 'manager'
        revision = (await self.read())['revision']
        self.during_publication_check(lambda: setattr(self, 'actor_level', 'organizer'))
        result = await self.request('reports', 'cancel_report', revision=revision, number='1', reason='Ошибка')
        self.assertEqual(self.actor_level, 'organizer')
        self.assertEqual(result['status'], 'failed')
        self.assertIsNone(self.store.report(GUILD, 1)['cancelled_at'])

    async def test_concurrent_notice_channel_edit_preserves_discord_update(self):
        save = self.store.set_payout_notice_channel

        def switch_notice_channel(guild, actor, channel, **kwargs):
            save(guild, actor, OTHER)
            return save(guild, actor, channel, **kwargs)

        self.store.set_payout_notice_channel = switch_notice_channel
        await self.write('notice_channel', 'payouts', channel=CHANNEL, status='failed')
        self.assertEqual(self.store.payout_notice_channel(GUILD), OTHER)

    async def test_payout_thresholds_bank_and_publications_use_existing_discord_cards(self):
        await self.create()
        await self.write('create_sheet', 'payouts', channel=CHANNEL, week='0', bank='300',
                         minMp='1', minPoints='15')
        sheet = self.store.payout_sheet(GUILD, 1)
        self.assertEqual([r['rank'] for r in sheet['rows']], [6, 5])
        self.assertTrue(sheet['draft_message_id'])
        old = await self.read('payouts')
        await self.write('change_bank', 'payouts', number='1', bank='999')
        stale = await self.request('payouts', 'approve', revision=old['revision'], number='1')
        self.assertEqual(stale['status'], 'failed')
        await self.write('edit_player', 'payouts', number='1', player=OTHER, choice='exclude')
        await self.write('edit_player', 'payouts', number='1', player=OTHER, choice='restore')
        await self.write('edit_player', 'payouts', number='1', player=OTHER, choice='6')
        await self.write('approve', 'payouts', number='1')
        sheet = self.store.payout_sheet(GUILD, 1)
        self.assertEqual(sheet['state'], 'approved')
        self.assertEqual(sum(r['amount'] for r in sheet['rows']), 999)
        self.assertEqual([r['rank'] for r in sheet['rows']], [6, 6])
        for _ in range(2):
            await self.write('publish', 'payouts', number='1', channel=CHANNEL)
        self.assertEqual(len(self.sent), 3)
        await self.write('notice_channel', 'payouts', channel=CHANNEL)
        self.guild.get_member.return_value = await self.fetch_member(int(PLAYER))
        await self.write('notify', 'payouts', number='1', player=PLAYER)
        self.assertTrue(self.store.get_payout_notice(GUILD, 1, PLAYER)['message_id'])
        paid = await self.write('paid', 'payouts', number='1')
        self.assertIn('ролей', paid['message'])
        self.assertEqual(self.store.payout_sheet(GUILD, 1)['state'], 'paid')

    async def test_invalid_payout_target_and_cancellation(self):
        await self.create()
        await self.write('create_sheet', 'payouts', channel=OTHER, week='0', bank='100', status='failed')
        self.assertEqual(self.store.payout_sheets(GUILD), [])
        await self.write('create_sheet', 'payouts', channel=CHANNEL, week='0', bank='100')
        await self.write('approve', 'payouts', number='1', status='failed')
        await self.write('cancel_sheet', 'payouts', number='1')
        self.assertEqual(self.store.payout_sheet(GUILD, 1)['state'], 'cancelled')
        self.assertEqual(len(self.sent), 2)
