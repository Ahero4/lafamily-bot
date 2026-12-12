"""Изоляция семей при повторной доставке, удалении карточек и восстановлении БД."""
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
from discord import app_commands

import deploy
from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.modules.events.models import Draft, new_direct_report_request_id
from lafamily.storage.database import Store


GUILD, ACTOR, CHANNEL, MESSAGE, CLIENT = [int(str(i) * 18) for i in range(1, 6)]


def interaction(guild_id=GUILD, actor=ACTOR, *, admin=False):
    channel = MagicMock(spec=discord.TextChannel)
    member = SimpleNamespace(id=actor, bot=False, roles=[], send=AsyncMock())
    guild = SimpleNamespace(
        id=guild_id, me=SimpleNamespace(id=CLIENT), fetch_channel=AsyncMock(return_value=channel),
        fetch_member=AsyncMock(return_value=member),
    )
    channel.id = CHANNEL
    channel.guild = guild
    channel.permissions_for.return_value = discord.Permissions.all()
    return SimpleNamespace(
        guild_id=guild_id, guild=guild, user=member, channel_id=CHANNEL, channel=channel,
        permissions=discord.Permissions(administrator=admin),
        response=SimpleNamespace(type=None, is_done=Mock(return_value=False), send_message=AsyncMock(),
                                 defer=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock()),
        edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
    )


class PublicationRecoveryTests(unittest.TestCase):
    def test_unknown_result_blocks_retry_only_for_the_same_guild_and_release(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        for guild, version in (("11", "1.0.0"), ("11", "1.0.1"), ("22", "1.0.0")):
            self.assertTrue(store.claim_release(guild, version))
        store.save_release("22", "1.0.0", "9901")
        store.uncertain_release("11", "1.0.0")
        self.assertFalse(store.claim_release("11", "1.0.0"))
        self.assertEqual(store.release_publication("11", "1.0.0")["state"], "uncertain")
        self.assertEqual(store.release_publication("11", "1.0.1")["state"], "pending")
        delivered = store.release_publication("22", "1.0.0")
        self.assertEqual((delivered["state"], delivered["message_id"]), ("published", "9901"))


class BotCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.bot = FamilyBot(Config("local", CLIENT, GUILD, Path(":memory:"), message_content_intent=True), self.store)
        self.addAsyncCleanup(self.bot.close)

    def command(self, name):
        group, *rest = name.split()
        command = self.bot.tree.get_command(group, guild=discord.Object(id=GUILD))
        for sub in rest:
            command = command.get_command(sub)
        return command

    async def invoke(self, name, request, *args):
        command = self.command(name)
        if command.binding is not None:
            return await command.callback(command.binding, request, *args)
        return await command.callback(request, *args)


class LifecycleTests(BotCase):
    def draft(self, guild, actor, message):
        draft = Draft(str(guild), str(actor), str(CHANNEL), 1, "Сбор", 5, "2026-01-03T17:00:00.000Z",
                      request_id=new_direct_report_request_id())
        self.store.begin_report_draft(draft, str(CHANNEL), str(message), expires_at=0)

    def visible(self, guild):
        return {r["message_id"] for r in self.store.open_report_drafts(str(guild))}

    async def test_database_restore_closes_only_old_drafts_of_the_restored_guild(self):
        self.draft(GUILD, ACTOR, MESSAGE)
        self.draft(GUILD, ACTOR + 1, MESSAGE + 1)
        self.draft(GUILD + 1, ACTOR, MESSAGE + 2)
        self.assertEqual(self.visible(GUILD), {str(MESSAGE), str(MESSAGE + 1)})
        self.bot.startup_notice = (CHANNEL, "Восстановление завершено")
        await self.bot.events.restore(self.bot)
        self.assertEqual(self.visible(GUILD), set())
        self.assertEqual(self.visible(GUILD + 1), {str(MESSAGE + 2)})
        self.assertFalse(self.bot.persistent_views)

    async def test_single_deleted_message_closes_only_matching_draft_when_database_is_ready(self):
        self.draft(GUILD, ACTOR, MESSAGE)
        self.draft(GUILD, ACTOR + 1, MESSAGE + 1)
        await self.bot.events.restore(self.bot)
        notice = SimpleNamespace(guild_id=GUILD, message_id=MESSAGE)
        await self.bot.on_raw_message_delete(SimpleNamespace(guild_id=GUILD + 1, message_id=MESSAGE))
        self.bot.backups.restoring = True
        await self.bot.on_raw_message_delete(notice)
        self.assertEqual(self.visible(GUILD), {str(MESSAGE), str(MESSAGE + 1)})
        self.bot.backups.restoring = False
        await self.bot.on_raw_message_delete(notice)
        await self.bot.on_raw_message_delete(notice)
        self.assertEqual(self.visible(GUILD), {str(MESSAGE + 1)})

    async def test_gate_refuses_other_servers_direct_messages_and_commands_during_restore(self):
        for guild in (GUILD + 1, None):
            event = interaction(guild)
            self.assertFalse(await self.bot.tree.interaction_check(event))
            event.response.send_message.assert_awaited_once_with(
                "Команда доступна только на сервере семьи.", ephemeral=True)
        self.bot.backups.restoring = True
        blocked = interaction(GUILD)
        self.assertFalse(await self.bot.tree.interaction_check(blocked))
        blocked.response.send_message.assert_awaited_once_with(
            "База восстанавливается. Дождитесь переподключения бота.", ephemeral=True)
        self.bot.backups.restoring = False
        allowed = interaction(GUILD)
        self.assertTrue(await self.bot.tree.interaction_check(allowed))
        allowed.response.send_message.assert_not_awaited()

    async def test_discord_and_event_failures_do_not_disclose_player_data(self):
        event = interaction(GUILD)
        await self.bot.tree.on_error(event, app_commands.AppCommandError("private command argument"))
        event.response.send_message.assert_awaited_once_with(
            "Проверьте параметры и доступ к команде. Справка: /помощь.", ephemeral=True)
        with self.assertLogs("lafamily.errors", level="ERROR") as record:
            try:
                raise RuntimeError("private exception text")
            except RuntimeError:
                await self.bot.on_error("on_message", "private argument", key="private keyword")
        self.assertIn("on_message", record.output[0])
        self.assertIn("RuntimeError", record.output[0])
        self.assertNotIn("private", str(record.output))

    async def test_deploy_synchronizes_family_commands_once_without_opening_a_gateway(self):
        config = Config("test-only-value", CLIENT, GUILD, Path("unused.sqlite"))
        registry = AsyncMock(return_value=[])
        output = StringIO()

        async def offline_login(client, token):
            self.assertEqual(token, "test-only-value")
            self.assertEqual(client.store.path, ":memory:")
            await client.setup_hook()

        with (patch.object(deploy, "load_config", return_value=config),
              patch.object(discord.Client, "login", offline_login),
              patch.object(discord.Client, "connect", new_callable=AsyncMock) as gateway,
              patch.object(discord.http.HTTPClient, "bulk_upsert_guild_commands", registry),
              redirect_stdout(output)):
            await deploy.deploy()

        gateway.assert_not_awaited()
        registry.assert_awaited_once()
        self.assertEqual(registry.await_args.args, (CLIENT, GUILD))
        commands = registry.await_args.kwargs["payload"]
        names = {cmd["name"] for cmd in commands}
        self.assertTrue({"помощь", "мп", "баллы", "скупщик", "розыгрыши"} <= names)
        self.assertEqual(output.getvalue(), f"Команды LaFamily зарегистрированы: {len(commands)}.\n")
