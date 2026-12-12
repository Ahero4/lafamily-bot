"""Личное тематическое меню справки и покрытие зарегистрированных команд."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.info import ACCESS_LABELS, command_usage, registered_help_commands
from lafamily.info_guides import COMMAND_GUIDES

GUILD = 111111111111111111
OWNER = 777777777777777777


class HelpMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.bot = FamilyBot(Config('fake', OWNER, GUILD, Path(':memory:')), self.store)
        self.addAsyncCleanup(self.bot.close)
        self.guild = discord.Object(id=GUILD)

    def interaction(self, *, admin=False, roles=(), user_id=OWNER, guild_id=GUILD):
        return SimpleNamespace(
            guild_id=guild_id, guild=discord.Object(id=guild_id),
            user=SimpleNamespace(id=user_id, roles=[discord.Object(id=role) for role in roles]),
            permissions=discord.Permissions(administrator=admin),
            response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock(),
                                     is_done=lambda: False, type=None),
            edit_original_response=AsyncMock(),
        )

    async def open_menu(self, *, admin=False):
        interaction = self.interaction(admin=admin)
        await self.bot.tree.get_command('помощь', guild=self.guild).callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        view = payload['view']
        self.addCleanup(view.stop)
        return interaction, payload['embed'], view

    async def test_opens_personal_menu_with_section_buttons(self):
        before = self.store.db.total_changes
        _, embed, view = await self.open_menu()
        self.assertEqual(embed.title, 'LaFamily • помощь')
        self.assertGreater(len(view.children), 3)
        self.assertTrue(all(isinstance(button, discord.ui.Button) and not button.disabled
                            for button in view.children))
        self.assertEqual(self.store.db.total_changes, before)

    def button(self, view, label):
        return next(button for button in view.children if button.label == label)

    async def click(self, view, label, *, admin=False, roles=()):
        button = self.button(view, label)
        self.assertFalse(button.disabled)
        interaction = self.interaction(admin=admin, roles=roles)
        await button.callback(interaction)
        payload = interaction.response.edit_message.call_args.kwargs
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIs(payload['view'], view)
        return payload['embed']

    async def test_topics_cover_exact_visible_leaf_commands_and_show_usage_and_permissions(self):
        from lafamily.help_topics import HELP_TOPICS, help_topic_for

        registered = {c.qualified_name: c for c in registered_help_commands(self.bot.tree, GUILD)}
        self.assertEqual(set(registered), set(COMMAND_GUIDES))
        for admin in (False, True):
            with self.subTest(admin=admin):
                _, _, view = await self.open_menu(admin=admin)
                roles = {path: command for path, command in registered.items()
                         if admin or not command.extras.get('hidden')}
                topics = [key for key in HELP_TOPICS
                          if any(help_topic_for(path) == key for path in roles)]
                self.assertEqual([button.label for button in view.children],
                                 [HELP_TOPICS[key][0] for key in topics])
                covered = []
                for key in topics:
                    title, _, workflow = HELP_TOPICS[key]
                    embed = await self.click(view, title, admin=admin)
                    self.assertIn(workflow, embed.description)
                    self.assertTrue(self.button(view, 'Назад').disabled)
                    pages = [embed]
                    while not self.button(view, 'Далее').disabled:
                        pages.append(await self.click(view, 'Далее', admin=admin))
                    if len(pages) > 1:
                        back = await self.click(view, 'Назад', admin=admin)
                        self.assertEqual(back.to_dict(), pages[-2].to_dict())
                    for page in pages:
                        self.assertLessEqual(len(page), 6000)
                        self.assertLessEqual(len(page.fields), 25)
                        for field in page.fields:
                            self.assertLessEqual(len(field.value), 1024)
                            status, path = field.name.split(' /', 1)
                            command = roles[path]
                            level = command.extras.get('access', 'all')
                            self.assertEqual(help_topic_for(path), key)
                            self.assertEqual(status, '✅' if admin or level == 'all' else '🔒')
                            self.assertIn(f'`{command_usage(command)}`', field.value)
                            self.assertIn(command.description, field.value)
                            self.assertIn(ACCESS_LABELS[level], field.value)
                            self.assertIn(COMMAND_GUIDES[path], field.value)
                            covered.append(path)
                    home = await self.click(view, 'К разделам', admin=admin)
                    self.assertEqual(home.title, 'LaFamily • помощь')
                self.assertCountEqual(covered, roles.keys())

    async def test_buttons_check_owner_and_server_restore_on_error_and_close_after_timeout(self):
        original, _, view = await self.open_menu()
        initial = view.children.copy()
        for wrong in (self.interaction(user_id=OWNER + 1), self.interaction(guild_id=GUILD + 1)):
            self.assertFalse(await view.interaction_check(wrong))
            self.assertTrue(wrong.response.send_message.call_args.kwargs['ephemeral'])
            with self.assertRaises(UserError):
                await initial[0].callback(wrong)
            wrong.response.edit_message.assert_not_awaited()

        click = self.interaction()
        click.response.edit_message.side_effect = OSError('network')
        with self.assertRaises(OSError):
            await initial[0].callback(click)
        self.assertEqual(view.children, initial)

        await view.on_timeout()
        self.assertTrue(all(button.disabled for button in view.children))
        original.edit_original_response.assert_awaited_with(view=view)
        with self.assertRaises(UserError):
            await initial[0].callback(click)

    async def test_hidden_commands_require_current_discord_admin_access_on_topic_click(self):
        from lafamily.help_topics import HELP_TOPICS

        _, _, view = await self.open_menu(admin=True)
        title = HELP_TOPICS['reactions'][0]
        # Пользователь потерял права после открытия домашней страницы.
        embed = await self.click(view, title, admin=False)
        self.assertEqual(embed.title, 'LaFamily • помощь')
        self.assertNotIn(title, [button.label for button in view.children])

    async def test_pagination_reflects_reassigned_access_roles_after_opening_menu(self):
        from lafamily.help_topics import HELP_TOPICS

        old_organizer = 222222222222222222
        new_organizer = 333333333333333333
        manager = 444444444444444444
        channel = 555555555555555555
        self.store.configure(str(GUILD), str(OWNER), str(channel), str(old_organizer), str(manager))
        _, _, view = await self.open_menu()
        first = await self.click(view, HELP_TOPICS['events'][0], roles=(old_organizer,))
        self.assertIn('✅ /мп виды добавить', [field.name for field in first.fields])

        self.store.configure(str(GUILD), str(OWNER), str(channel), str(new_organizer), str(manager))
        second = await self.click(view, 'Далее', roles=(old_organizer,))
        self.assertIn('🔒 /мп создать', [field.name for field in second.fields])
        first = await self.click(view, 'Назад', roles=(new_organizer,))
        self.assertIn('✅ /мп виды добавить', [field.name for field in first.fields])

    async def test_registered_context_commands_are_accounted_for_separately(self):
        for kind in (discord.AppCommandType.user, discord.AppCommandType.message):
            self.assertEqual(self.bot.tree.get_commands(guild=self.guild, type=kind), [])
            self.assertEqual(self.bot.tree.get_commands(type=kind), [])

    async def test_command_registry_includes_genuine_global_commands_and_checks_duplicate_paths(self):
        @self.bot.tree.command(name='глобал', description='Глобальная команда для проверки справки')
        async def global_command(interaction: discord.Interaction):
            pass

        @self.bot.tree.command(name='чужая', description='Команда другого сервера', guild=discord.Object(id=GUILD + 1))
        async def other_guild_command(interaction: discord.Interaction):
            pass

        paths = {command.qualified_name for command in registered_help_commands(self.bot.tree, GUILD)}
        self.assertIn('глобал', paths)
        self.assertIn('помощь', paths)
        self.assertNotIn('чужая', paths)

        @self.bot.tree.command(name='глобал', description='Конфликт имён для проверки справки', guild=self.guild)
        async def guild_command(interaction: discord.Interaction):
            pass

        with self.assertRaisesRegex(ValueError, 'глобал'):
            registered_help_commands(self.bot.tree, GUILD)
