import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from lafamily.portal.control_common import field, form, panel, row
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.portal.portal_sync import PortalSync

GUILD = '111111111111111111'
ACTOR = '222222222222222222'
ROLE = '333333333333333333'
MANAGER = '444444444444444444'
ORIGIN = 'https://family.invalid'
TOKEN = 'unit-secret'
PANEL = panel('Сводка', [row('Баллы', 12)], [
    form('edit', 'Изменить', [field('eventId', 'Мероприятие', 'select', options=[(123, 'Сбор')])]),
])


def command(**changes):
    return dict(dict(id=str(uuid4()), section='reports', actorDiscordId=ACTOR, action='read',
                     params={}, revision='', expiresAt='2099-01-01T00:00:00Z'), **changes)


def member(guild, *roles, admin=False):
    return SimpleNamespace(id=int(ACTOR), guild=guild, bot=False,
                           guild_permissions=SimpleNamespace(administrator=admin),
                           roles=[SimpleNamespace(id=int(key)) for key in roles])


class ControlPanelTests(unittest.TestCase):
    def test_revision_and_options_bind_forms_to_displayed_values(self):
        select = field('eventId', 'Мероприятие', 'select', options=[(123, 'Сбор')])
        self.assertEqual(select['options'], [{'value': '123', 'label': 'Сбор'}])
        forms = [form('edit', 'Изменить', [select])]
        data = panel('Сводка', [row('Баллы', 12)], forms)
        self.assertEqual(data['rows'], [{'title': 'Баллы', 'detail': '12'}])
        self.assertEqual(data, panel('Сводка', [row('Баллы', 12)], forms))
        self.assertNotEqual(data['revision'], panel('Сводка', [row('Баллы', 10)], forms)['revision'])
        self.assertNotEqual(data['revision'], panel('Сводка', data['rows'], [])['revision'])


class PortalControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from lafamily.portal.portal_control import PortalControl

        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / 'control.sqlite'
        self.guild = Mock(id=int(GUILD))
        self.guild.fetch_member = AsyncMock(return_value=member(self.guild, ROLE))
        self.client = Mock(config=SimpleNamespace(guild_id=GUILD), backups=SimpleNamespace(restoring=False))
        self.client.is_ready.return_value = True
        self.client.get_guild.return_value = self.guild
        self.client.store = Store(self.path)
        self.addCleanup(lambda: self.client.store.close())
        self.client.store.configure(GUILD, ACTOR, ACTOR, ROLE, MANAGER)
        self.control = PortalControl(self.client, ORIGIN, TOKEN)
        self.dispatch = self.enterContext(patch('lafamily.portal.portal_control.dispatch',
                                                new=AsyncMock(return_value=dict(message='Готово', panel=PANEL))))
        self.session = MagicMock()

    async def exchange(self, *commands, ack=(), status=200, **changes):
        response = self.session.post.return_value.__aenter__.return_value
        response.status = status
        response.json = AsyncMock(return_value=dict(dict(version=1, ack=list(ack), commands=list(commands)), **changes))
        await self.control.exchange(self.session)
        return self.session.post.call_args.kwargs['json']['results']

    async def test_authenticated_read_durable_until_explicit_ack(self):
        cmd = command()
        self.assertEqual(await self.exchange(cmd), [])
        self.session.post.assert_called_once_with(
            ORIGIN + '/api/integrations/family-bot/control',
            headers={'Origin': ORIGIN, 'Authorization': 'Bearer ' + TOKEN},
            json=dict(version=1, guildId=GUILD, results=[]), allow_redirects=False)
        self.guild.fetch_member.assert_awaited_with(int(ACTOR))
        ctx, read = self.dispatch.await_args.args
        self.assertEqual((ctx.guild_id, ctx.actor_id, ctx.level), (GUILD, ACTOR, 'organizer'))
        self.assertEqual(read, cmd)
        self.assertEqual((await ctx.db('settings', GUILD))['organizer_role_ids'], [ROLE])
        expected = [dict(id=cmd['id'], status='success', message='Готово', panel=PANEL)]
        self.assertEqual(await self.exchange(cmd), expected)
        self.client.store.close()
        self.client.store = Store(self.path)
        self.assertEqual(await self.exchange(ack=[cmd['id']]), expected)
        self.assertEqual(await self.exchange(), [])
        self.assertEqual(self.dispatch.await_count, 3)

    async def test_unacknowledged_read_rechecks_channel_access_and_revision(self):
        for changed in (UserError('Канал недоступен.'), dict(message='Новая версия', panel=dict(PANEL, revision='new'))):
            self.dispatch.side_effect = [dict(message='Готово', panel=PANEL), changed]
            cmd = command()
            await self.exchange(cmd)
            result, = await self.exchange(ack=[cmd['id']])
            self.assertEqual(result['status'], 'failed')
            self.assertNotIn('panel', result)

    def edit(self, **changes):
        return command(**dict(dict(action='edit', revision=PANEL['revision'], params={'eventId': '123'}), **changes))

    async def test_only_current_form_can_execute_and_confirmed_write_is_never_reapplied(self):
        cmd = self.edit()
        await self.exchange(cmd)
        self.assertEqual([call.args[1]['action'] for call in self.dispatch.await_args_list], ['read', 'edit'])
        expected = [dict(id=cmd['id'], status='success', message='Готово')]
        self.assertEqual(await self.exchange(ack=[cmd['id']]), expected)
        await self.exchange(cmd)
        self.assertEqual(await self.exchange(ack=[cmd['id']]), expected)
        await self.exchange(dict(cmd, actorDiscordId=MANAGER))
        conflict, = await self.exchange()
        self.assertEqual(conflict['status'], 'uncertain')
        self.assertNotIn('panel', conflict)
        self.assertEqual(self.dispatch.await_count, 2)

    async def test_stale_and_invalid_parameters_never_reach_write(self):
        for changes in (dict(revision='old'), dict(action='delete'), dict(params={}),
                        dict(params={'eventId': '123', 'admin': 'true'}), dict(params={'eventId': '999'}),
                        dict(params={'eventId': ''}), dict(params={'eventId': 123})):
            with self.subTest(changes=changes):
                cmd = self.edit(**changes)
                await self.exchange(cmd)
                result, = await self.exchange(ack=[cmd['id']])
                self.assertEqual(result['status'], 'failed')
                self.assertNotIn('panel', result)
        self.assertTrue(all(call.args[1]['action'] == 'read' for call in self.dispatch.await_args_list))

    async def test_role_revocation_during_revision_check_blocks_write(self):
        self.guild.fetch_member.side_effect = [member(self.guild, MANAGER), member(self.guild, ROLE)]
        cmd = self.edit()
        await self.exchange(cmd)
        result, = await self.exchange()
        self.assertEqual(result['status'], 'failed')
        ctx, read = self.dispatch.await_args.args
        self.assertEqual((ctx.level, read['action'], read['revision'], read['params']), ('manager', 'read', '', {}))

    async def test_only_verified_actors_can_receive_panels(self):
        other = Mock(id=int(MANAGER))
        for actor in (member(self.guild), member(other, ROLE), member(self.guild, ROLE)):
            if actor.guild is self.guild and actor.roles:
                actor.bot = True
            self.guild.fetch_member.return_value = actor
            cmd = command()
            await self.exchange(cmd)
            result, = await self.exchange(ack=[cmd['id']])
            self.assertEqual(result['status'], 'failed')
        self.dispatch.assert_not_awaited()
        self.guild.fetch_member.side_effect = [member(self.guild, admin=True), member(self.guild)]
        cmd = command()
        await self.exchange(cmd)
        self.assertEqual(self.dispatch.await_args.args[0].level, 'admin')
        result, = await self.exchange(ack=[cmd['id']])
        self.assertNotIn('panel', result)
        self.assertEqual(result['status'], 'failed')

    async def test_control_start_requires_matching_server_and_runs_independently_of_signup(self):
        config = dict(FAMILY_BOT_SYNC_URL=ORIGIN + '/api/integrations/family-bot',
                      FAMILY_BOT_SYNC_TOKEN=TOKEN, FAMILY_BOT_GUILD_ID=GUILD,
                      FAMILY_BOT_SYNC_CHANNEL_IDS=ROLE)
        self.client.events.views = {}
        self.client.events.resume_publications = AsyncMock()
        reached = asyncio.Event()
        session = MagicMock()

        async def hold_signup():
            await asyncio.Event().wait()

        def respond(url, **kwargs):
            context = MagicMock()
            response = context.__aenter__.return_value
            response.status = 200
            if url.endswith('/control'):
                reached.set()
                response.status = 404
            else:
                response.json = AsyncMock(side_effect=hold_signup)
            return context

        session.post.side_effect = respond
        with patch.dict('os.environ', config), patch('lafamily.portal.portal_sync.aiohttp.ClientSession') as factory:
            factory.return_value.__aenter__.return_value = session
            sync = PortalSync(self.client)
            try:
                sync.start()
                sync.start()
                await asyncio.wait_for(reached.wait(), timeout=1)
            finally:
                await sync.close()
            urls = [call.args[0] for call in session.post.call_args_list]
            self.assertCountEqual(urls, [config['FAMILY_BOT_SYNC_URL'], config['FAMILY_BOT_SYNC_URL'] + '/control'])
            with patch.dict('os.environ', FAMILY_BOT_GUILD_ID=MANAGER), self.assertLogs(level='ERROR'):
                blocked = PortalSync(self.client)
                blocked.start()
                await asyncio.sleep(0)
                await blocked.close()
            self.assertEqual(len(urls), session.post.call_count)

    async def test_lost_http_response_and_bad_ack_never_drop_results(self):
        cmd = command()
        await self.exchange(cmd)
        ack = [cmd['id']]
        expected = [dict(id=cmd['id'], status='success', message='Готово', panel=PANEL)]
        with self.assertNoLogs(level='WARNING'):
            for status in (404, 405):
                self.assertEqual(await self.exchange(ack=ack, status=status), expected)
        for status in (302, 401, 500):
            with self.assertRaises(RuntimeError):
                await self.exchange(ack=ack, status=status)
        for invalid in (dict(version=True), dict(version=2), dict(ack=[str(uuid4())]),
                        dict(ack=ack * 2), dict(guildId=ROLE), dict(commands=[command()] * 4)):
            with self.assertRaises(ValueError):
                await self.exchange(**dict({'ack': ack}, **invalid))
        self.assertEqual(await self.exchange(ack=ack), expected)
        self.assertEqual(await self.exchange(), [])

    async def test_crash_after_possible_external_effect_never_repeats_it(self):
        cmd = self.edit()
        self.dispatch.side_effect = [dict(message='Готово', panel=PANEL), asyncio.CancelledError]
        with self.assertRaises(asyncio.CancelledError):
            await self.exchange(cmd)
        self.client.store.close()
        self.client.store = Store(self.path)
        result, = await self.exchange(cmd)
        self.assertEqual(result['status'], 'uncertain')
        self.assertEqual(await self.exchange(ack=[cmd['id']]), [result])
        self.assertEqual(self.dispatch.await_count, 2)

    async def test_external_failure_does_not_expose_exception_text(self):
        cmd = self.edit()
        self.dispatch.side_effect = [dict(message='Готово', panel=PANEL), RuntimeError(TOKEN)]
        with self.assertLogs('lafamily.portal.portal_control', level='WARNING') as logs:
            await self.exchange(cmd)
        result, = await self.exchange(cmd)
        self.assertEqual(result['status'], 'uncertain')
        self.assertNotIn(TOKEN, str(result) + str(logs.output))
        self.assertEqual(self.dispatch.await_count, 2)

    async def test_restoring_skips_poll_and_stops_before_write(self):
        self.client.backups.restoring = True
        await self.control.exchange(self.session)
        self.session.post.assert_not_called()
        self.client.backups.restoring = False

        async def start_restore(ctx, cmd):
            self.client.backups.restoring = True
            return dict(message='Готово', panel=PANEL)

        self.dispatch.side_effect = start_restore
        await self.exchange(self.edit(), command())
        self.dispatch.assert_awaited_once()
        self.assertEqual(self.dispatch.await_args.args[1]['action'], 'read')

    async def test_old_channel_expiry_foreign_server_and_untrusted_read_are_rejected(self):
        for changes in (dict(expiresAt='2000-01-01T01:00:00Z'), dict(expiresAt='2099-01-01T00:00:00'),
                        dict(section='bad'), dict(guildId=ROLE), dict(params={'level': 'admin'}),
                        dict(actorDiscordId=123), dict(revision='fake')):
            cmd = command(**changes)
            await self.exchange(cmd)
            result, = await self.exchange(ack=[cmd['id']])
            self.assertEqual(result['status'], 'failed')
        self.dispatch.assert_not_awaited()

    def test_select_choices_and_field_names_must_be_valid_for_web_schema(self):
        for name in ('toString', 'constructor', 'hasOwnProperty'):
            with self.assertRaises(ValueError):
                field(name, 'Поле')
        with self.assertRaises(ValueError):
            field('playerId', 'Участник', 'select', options=[])
        self.assertEqual(row('a' * 159 + '🌙', 'b')['title'], 'a' * 159)
        with self.assertRaises(ValueError):
            form('read', 'Подмена', [])

    async def test_conflicting_redelivery_does_not_replace_authentic_receipt(self):
        cmd = self.edit()
        await self.exchange(cmd)
        original, = await self.exchange(ack=[cmd['id']])
        await self.exchange(dict(cmd, actorDiscordId=ROLE))
        conflict, = await self.exchange(ack=[cmd['id']])
        self.assertEqual(conflict['status'], 'uncertain')
        await self.exchange(cmd)
        self.assertEqual(await self.exchange(ack=[cmd['id']]), [original])
        self.assertEqual(self.dispatch.await_count, 2)

    async def test_repeated_read_after_ack_still_checks_access(self):
        cmd = command()
        for _ in range(2):
            await self.exchange(cmd)
            result, = await self.exchange(ack=[cmd['id']])
            self.assertEqual(result['panel'], PANEL)
        self.guild.fetch_member.return_value = member(self.guild)
        await self.exchange(cmd)
        result, = await self.exchange(ack=[cmd['id']])
        self.assertEqual(result['status'], 'failed')
        self.assertNotIn('panel', result)

    async def test_real_worker_keeps_control_and_signup_receipts_separate(self):
        from lafamily.storage.async_database import DatabaseWorker

        original = self.client.store
        cmd = command(id=str(uuid4()).upper())
        original.portal_result(GUILD, cmd['id'])
        async with DatabaseWorker(self.path) as worker:
            self.client.store = worker
            try:
                await self.exchange(cmd)
                result, = await self.exchange(ack=[cmd['id']])
                self.assertEqual(result['status'], 'success')
                self.assertEqual(await self.exchange(), [])
            finally:
                self.client.store = original
        self.assertEqual(original.portal_batch(GUILD)['results'], [dict(id=cmd['id'], ok=True)])
