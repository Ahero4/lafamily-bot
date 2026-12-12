"""Страницы недельного рейтинга участников."""

import asyncio

import discord

from lafamily.storage.async_database import database_call
from lafamily.errors import UserError
from lafamily.modules.events.time import display_date
from lafamily.responses import send_error

RANKING_PAGE_SIZE = 40


class RankingView(discord.ui.View):
    def __init__(self, store, original, period):
        super().__init__(timeout=600)
        self.store = store
        self.latest_interaction = original
        self.period = period
        self.owner_id = original.user.id
        self.guild_id = original.guild_id
        self.page = 1
        self.lock = asyncio.Lock()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            raise UserError("Откройте свой рейтинг через /баллы рейтинг.")
        return True

    async def on_error(self, interaction, error, item):
        await send_error(interaction, error)

    async def rows(self, page):
        return await database_call(
            self.store, "statistics", str(self.guild_id), self.period,
            limit=RANKING_PAGE_SIZE + 1, offset=(page - 1) * RANKING_PAGE_SIZE,
        )

    async def show(self, edit, page):
        rows = await self.rows(page)
        requested_page = page
        if page > 1 and not rows:
            page = 1
            rows = await self.rows(page)

        lines = [f"{display_date(self.period[0])} — {display_date(self.period[1])} (Москва, конец не включён)", ""]
        for rank, row in enumerate(rows[:RANKING_PAGE_SIZE], start=(page - 1) * RANKING_PAGE_SIZE + 1):
            lines.append(f"{rank}. <@{row['user_id']}> — **{row['points']}** очк., МП: {row['events']}")
        if not rows:
            lines.append("Начислений за этот период нет.")
        embed = discord.Embed(title=f"Рейтинг • страница {page}", description="\n".join(lines))
        if page != requested_page:
            embed.set_footer(text=f"На странице {requested_page} нет участников. Показана первая страница.")

        previous_state = self.previous.disabled, self.next_page.disabled
        self.previous.disabled = page == 1
        self.next_page.disabled = len(rows) <= RANKING_PAGE_SIZE
        try:
            await edit(embed=embed, view=self, allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            self.previous.disabled, self.next_page.disabled = previous_state
            raise
        self.page = page

    async def move(self, interaction, button, delta):
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                raise UserError("Рейтинг закрыт. Выполните /баллы рейтинг заново.")
            # Discord мог обновить сообщение, даже если предыдущий запрос вернул ошибку.
            target = self.page if button.disabled else self.page + delta
            await self.show(interaction.edit_original_response, target)
            self.latest_interaction = interaction

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary, disabled=True)
    async def previous(self, interaction, button):
        await self.move(interaction, button, -1)

    @discord.ui.button(label="Далее", style=discord.ButtonStyle.primary, disabled=True)
    async def next_page(self, interaction, button):
        await self.move(interaction, button, 1)

    async def on_timeout(self):
        async with self.lock:
            self.previous.disabled = self.next_page.disabled = True
            try:
                await self.latest_interaction.edit_original_response(view=self)
            except discord.HTTPException:
                pass
