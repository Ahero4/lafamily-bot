"""Пользовательские настройки ролей с реальной регистрацией команд, без сети."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.confirmations import ConfirmAction
from lafamily.errors import UserError
from lafamily.storage.database import Store


GUILD, OWNER, CHANNEL, ORGANIZER, MANAGER, SECOND, THIRD = [str(n) * 18 for n in range(1, 8)]


def member(user_id, *roles):
    return SimpleNamespace(id=int(user_id), roles=[discord.Object(id=int(r)) for r in roles], bot=False)


class DiscordCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.bot = FamilyBot(Config("fake", 123, int(GUILD), Path(":memory:")), self.store)
        self.addAsyncCleanup(self.bot.close)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id = int(CHANNEL)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.guild = SimpleNamespace(id=int(GUILD), me=discord.Object(id=123),
                                     fetch_channel=AsyncMock(return_value=self.channel))
        self.channel.guild = self.guild

    def command(self, path):
        root, *parts = path.split()
        command = self.bot.tree.get_command(root, guild=discord.Object(id=int(GUILD)))
        for part in parts:
            command = command.get_command(part)
        return command

    def interaction(self, user=OWNER, *roles, admin=False):
        response = SimpleNamespace(type=None, send_message=AsyncMock(), send_modal=AsyncMock(),
                                   edit_message=AsyncMock(), autocomplete=AsyncMock())
        response.is_done = lambda: response.type is not None

        async def defer(*, ephemeral=False, thinking=False):
            response.type = (discord.InteractionResponseType.deferred_channel_message if thinking
                             else discord.InteractionResponseType.deferred_message_update)

        response.defer = AsyncMock(side_effect=defer)
        return SimpleNamespace(guild=self.guild, guild_id=int(GUILD), id=1234, user=member(user, *roles),
                               type=discord.InteractionType.component, channel=self.channel, channel_id=int(CHANNEL),
                               permissions=discord.Permissions(administrator=admin), response=response,
                               followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    @staticmethod
    def button(view, label):
        return next(x for x in view.walk_children() if getattr(x, "label", None) == label)

    async def private_error(self, view, request, item, operation, reason):
        """Имитируем маршрутизацию исключения discord.py на форме или кнопке."""
        with self.assertRaisesRegex(UserError, reason) as caught:
            await operation
        if isinstance(view, discord.ui.Modal):
            await view.on_error(request, caught.exception)
        else:
            await view.on_error(request, caught.exception, item)
        if request.response.type == discord.InteractionResponseType.deferred_channel_message:
            request.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            request.edit_original_response.assert_awaited_once_with(content=str(caught.exception))
        else:
            send = request.followup.send if request.response.is_done() else request.response.send_message
            send.assert_awaited_once_with(str(caught.exception), ephemeral=True)
            request.edit_original_response.assert_not_awaited()
        request.response.edit_message.assert_not_awaited()


class RoleSettingsTests(DiscordCase):
    async def open_settings(self):
        self.roles = {}
        for role_id in (ORGANIZER, MANAGER, SECOND):
            role = MagicMock(spec=discord.Role)
            role.id = int(role_id)
            role.is_default.return_value = False
            self.roles[role.id] = role
        self.guild.get_role = self.roles.get
        self.guild.fetch_roles = AsyncMock(return_value=list(self.roles.values()))
        request = self.interaction(admin=True)
        await self.command("бот настройки").callback(request, self.channel)
        request.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        view = request.edit_original_response.await_args.kwargs["view"]
        self.addCleanup(view.finish)
        return view

    async def test_roles_take_effect_together_only_after_explicit_save(self):
        view = await self.open_settings()
        self.assertTrue(view.save.disabled)
        view.organizer_menu._values = [self.roles[int(ORGANIZER)], self.roles[int(SECOND)]]
        await view.organizer_menu.callback(self.interaction(admin=True))
        self.assertTrue(view.save.disabled)
        view.manager_menu._values = [self.roles[int(MANAGER)]]
        await view.manager_menu.callback(self.interaction(admin=True))
        self.assertFalse(view.save.disabled)
        self.assertIsNone(self.store.settings(GUILD))
        revoked = self.interaction()
        await self.private_error(view, revoked, view.save, view.save.callback(revoked), "администратору")
        self.assertIsNone(self.store.settings(GUILD))
        saved = self.interaction(admin=True)
        await view.save.callback(saved)
        self.assertIsNone(saved.edit_original_response.await_args.kwargs["view"])
        settings = self.store.settings(GUILD)
        self.assertEqual(settings["organizer_role_ids"], [ORGANIZER, SECOND])
        self.assertEqual(settings["manager_role_ids"], [MANAGER])
        self.assertEqual(settings["channel_id"], CHANNEL)

    async def test_cancel_and_expiry_close_the_form_without_committing_the_changed_role(self):
        self.store.configure(GUILD, OWNER, CHANNEL, ORGANIZER, MANAGER)
        previous = self.store.settings(GUILD)
        for action in ("cancel", "timeout"):
            with self.subTest(action=action):
                view = await self.open_settings()
                changed = self.interaction(admin=True)
                view.organizer_menu._values = [self.roles[int(SECOND)]]
                await view.organizer_menu.callback(changed)
                if action == "cancel":
                    closed = self.interaction(admin=True)
                    await view.cancel.callback(closed)
                    self.assertIn("отменена", closed.edit_original_response.await_args.kwargs["content"])
                else:
                    closed = changed
                    await view.on_timeout()
                    self.assertIn("истёк", closed.edit_original_response.await_args.kwargs["content"])
                self.assertIsNone(closed.edit_original_response.await_args.kwargs["view"])
                self.assertTrue(view.is_finished())
                with self.assertRaisesRegex(UserError, "уже закрыта"):
                    await view.save.callback(self.interaction(admin=True))
                self.assertEqual(self.store.settings(GUILD), previous)

    async def test_lost_manager_role_stops_a_previously_authorized_confirmation(self):
        self.store.configure(GUILD, OWNER, CHANNEL, ORGANIZER, MANAGER)
        operation = AsyncMock()
        view = ConfirmAction(self.store, self.interaction(OWNER, MANAGER), "manager", operation)
        self.addCleanup(view.stop)
        self.assertTrue(await view.interaction_check(self.interaction(OWNER, MANAGER)))
        revoked = self.interaction(OWNER, ORGANIZER)
        await self.private_error(view, revoked, view.confirm, view.confirm.callback(revoked), "роль")
        operation.assert_not_awaited()
        self.assertFalse(view.is_finished())
