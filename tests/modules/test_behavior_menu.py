"""Владение личным меню, закрытые страницы справки и выбор каналов."""
from unittest.mock import Mock

import discord

from lafamily.info import HelpPages
from lafamily.modules.events.ranking import RankingView
from lafamily.modules.menu import MenuLauncher
from tests.modules.test_behavior_discord import DiscordCase, GUILD, OWNER, CHANNEL, SECOND


class NavigationTests(DiscordCase):
    async def section(self, name, admin=False):
        request = self.interaction(admin=admin)
        await self.bot.menu.show_section(request, name=name)
        return request.response.edit_message.await_args.kwargs["view"]

    async def test_invalid_server_and_foreign_menu_do_not_reveal_data(self):
        launcher = MenuLauncher(self.bot.menu)
        wrong = self.interaction()
        wrong.guild_id = 123
        await self.private_error(launcher, wrong, launcher.open, launcher.open.callback(wrong), "сервере семьи")
        home = self.bot.menu.home_view(self.interaction())
        guest = self.interaction(SECOND)
        await self.private_error(home, guest, self.button(home, "Профиль"),
                                 home.interaction_check(guest), "собственное меню")
        ranking = RankingView(self.store, self.interaction(), ("2026-01-05", "2026-01-12"))
        stranger = self.interaction(SECOND)
        await self.private_error(ranking, stranger, ranking.next_page,
                                 ranking.interaction_check(stranger), "свой рейтинг")
        self.assertEqual(ranking.page, 1)

    async def test_price_picker_checks_permission_of_price_channel_even_from_another_channel(self):
        price_channel = "888888888888888888"
        self.store.configure_prices(GUILD, OWNER, price_channel)
        menu = await self.section("prices")
        select = next(x for x in menu.children if isinstance(x, discord.ui.Select))
        select._values = [next(x.value for x in select.options if x.label == "Медь")]
        self.channel.permissions_for.return_value = discord.Permissions.none()
        denied = self.interaction()
        await self.private_error(menu, denied, select, select.callback(denied), "каналу цен")
        self.guild.fetch_channel.assert_awaited_once_with(int(price_channel))
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        allowed = self.interaction()
        await select.callback(allowed)
        payload = allowed.edit_original_response.await_args.kwargs
        self.assertIn("История цен · Медь", payload["content"])
        self.assertIn("нет отчётов", payload["content"])
        self.assertNotIn("attachments", payload)

    async def test_channel_picker_opens_the_role_form_but_does_not_save_unconfirmed_channel(self):
        view = await self.section("events_channel", admin=True)
        select = next(x for x in view.children if isinstance(x, discord.ui.ChannelSelect))
        select._values = [self.channel]
        self.guild.get_channel = Mock(return_value=self.channel)
        revoked = self.interaction()
        await self.private_error(view, revoked, select, select.callback(revoked), "администратору")
        self.guild.get_channel.assert_not_called()
        allowed = self.interaction(admin=True)
        await select.callback(allowed)
        payload = allowed.edit_original_response.await_args.kwargs
        self.addCleanup(payload["view"].finish)
        self.assertIn(f"<#{CHANNEL}>", payload["content"])
        self.assertTrue(payload["view"].save.disabled)
        self.assertIsNone(self.store.settings(GUILD))

    async def test_invalid_bank_rejected_before_publication(self):
        view = await self.section("payouts", admin=True)
        opening = self.interaction(admin=True)
        await self.button(view, "Открыть черновик премий").callback(opening)
        modal = opening.response.send_modal.await_args.args[0]
        modal.children[0].component._value = "-100"
        invalid = self.interaction(admin=True)
        await self.private_error(modal, invalid, None, modal.on_submit(invalid), "Банк премии")
        self.channel.send.assert_not_called()

    async def test_help_page_counter_is_inert_even_on_delayed_click_and_expired_page_is_private(self):
        pages = [discord.Embed(title="Правила"), discord.Embed(title="Команды")]
        view = HelpPages(self.interaction(), pages)
        move = self.interaction()
        await view.next_page.callback(move)
        self.assertEqual(move.response.edit_message.await_args.kwargs["embed"].title, "Команды")
        counter = self.button(view, "2 / 2")
        self.assertTrue(counter.disabled)
        delayed = self.interaction()
        await counter.callback(delayed)
        delayed.response.edit_message.assert_not_awaited()
        delayed.response.send_message.assert_not_awaited()
        delayed.edit_original_response.assert_not_awaited()
        self.assertEqual(view.index, 1)
        self.assertFalse(view.previous.disabled)
        self.assertTrue(view.next_page.disabled)
        await view.on_timeout()
        expired = self.interaction()
        await self.private_error(view, expired, view.previous, view.previous.callback(expired), "Справка закрыта")
        self.assertTrue(all(item.disabled for item in view.children))
        self.assertEqual(view.index, 1)
