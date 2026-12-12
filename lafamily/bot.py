"""Подключение Discord отделено от функциональных модулей семьи."""

import asyncio
import logging
import sys

import discord
from discord import app_commands

from lafamily.config import Config
from lafamily.portal.portal_sync import PortalSync
from lafamily.modules.raffle_announcements import RaffleAnnouncements
from lafamily.modules.raffles import RaffleButton, RafflePortal, register_raffles
from lafamily.modules.join_verification import JoinConfirmButton, JoinVerification
from lafamily.modules.database_backups import DatabaseBackups, register_database_backups
from lafamily.modules.insights import register_insights
from lafamily.modules.planning import register_planning,SignupView
from lafamily.modules.health import HealthService,register_health
from lafamily.modules.announcements import AnnouncementService, AnnouncementCommands
from lafamily.modules.release_updates import ReleaseUpdates, register_release_updates
from lafamily.modules.bulk_reactions import register_bulk_reactions
from lafamily.modules.reaction_subscriptions import react_to_new_message
from lafamily.modules.reaction_roles import ReactionRoles, register_reaction_roles
from lafamily.errors import UserError
from lafamily.storage.database import Store
from lafamily.modules.events.commands import install_commands
from lafamily.modules.events.service import EventService
from lafamily.modules.events.ui import DraftDecision, answer_stale_draft_control
from lafamily.modules.events.payout_notices import PayoutNoticeButton
from lafamily.modules.events.ranked_payouts import PayoutDraftAction, PayoutPublicationUpdates
from lafamily.responses import send_error
from lafamily.diagnostics import log_error
from lafamily.modules.nicknames import register_nickname_command
from lafamily.modules.prices.service import PriceService
from lafamily.modules.prices.commands import register_price_commands
from lafamily.modules.barn import register_barn_commands
from lafamily.modules.menu import MenuLauncher, register_menu
from lafamily.modules.garden import GardenService, GardenReminderButton, register_garden
from lafamily.modules.onboarding import OnboardingService, EntryView, ReviewView, RecoveryView, register_onboarding

logger = logging.getLogger(__name__)


class FamilyTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if getattr(self.client, 'backups', None) and self.client.backups.restoring:
            await interaction.response.send_message('База восстанавливается. Дождитесь переподключения бота.', ephemeral=True)
            return False
        if interaction.guild_id != self.client.config.guild_id:
            await interaction.response.send_message("Команда доступна только на сервере семьи.", ephemeral=True)
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        await send_error(interaction, error)


class FamilyBot(discord.Client):
    def __init__(self, config: Config, store: Store):
        # Чтение сообщений для цен и список участников включаются отдельными флагами .env.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True  # Состав голосового канала для отчётов МП.
        intents.guild_messages = True
        intents.guild_reactions = True
        intents.message_content = config.message_content_intent
        intents.members = config.members_intent
        super().__init__(intents=intents, application_id=config.client_id,
                         allowed_mentions=discord.AllowedMentions.none(), proxy=config.proxy, chunk_guilds_at_startup=False)
        self.config = config
        self.store = store
        self.restore_request = None
        self.startup_notice = None
        self.events = EventService(store)
        self.payout_publications = PayoutPublicationUpdates(self)
        self.planning_card_lock = asyncio.Lock()
        self.portal_sync = PortalSync(self)
        self.raffles = RafflePortal(config.guild_id)
        self.raffle_announcements = RaffleAnnouncements(self, self.raffles)
        self.join_verification = JoinVerification(self, config.guild_id)
        self.announcements = AnnouncementService(self, store, config.guild_id)
        self.tree = FamilyTree(self, fallback_to_global=False)
        install_commands(self.tree, self.events, config.guild_id)
        register_raffles(self.tree, config.guild_id)
        self.tree.add_command(AnnouncementCommands(self.announcements), guild=discord.Object(id=config.guild_id))
        register_barn_commands(self.tree, store, config.guild_id)
        self.garden = GardenService(self, store, config.guild_id)
        register_garden(self.tree, self.garden, config.guild_id)
        self.onboarding = OnboardingService(store)
        register_onboarding(self.tree, self.onboarding, config.guild_id)
        register_nickname_command(self.tree, store, config.guild_id)
        self.release_updates = ReleaseUpdates(self, store, config.guild_id)
        register_release_updates(self.tree, self.release_updates, config.guild_id)
        self.prices = PriceService(self, store, config.guild_id)
        register_price_commands(self.tree, self.prices, config.guild_id)
        self.backups = DatabaseBackups(self, store, config.guild_id)
        register_database_backups(self.tree, self.backups, config.guild_id)
        register_insights(self.tree,self,store,config.guild_id)
        register_planning(self.tree,self,store,config.guild_id)
        self.reaction_roles = ReactionRoles(self, store, config.guild_id)
        register_reaction_roles(self.tree, self.reaction_roles)
        register_bulk_reactions(self.tree, config.guild_id, store)
        self.health=HealthService(self,store,config.guild_id)
        register_health(self.tree,self.health,config.guild_id)
        self.menu = register_menu(self)

    async def setup_hook(self):
        self.add_view(MenuLauncher(self.menu))
        self.add_dynamic_items(GardenReminderButton, RaffleButton, JoinConfirmButton,
                               PayoutDraftAction, PayoutNoticeButton, DraftDecision)
        # Постоянные кнопки продолжают работать после перезапуска.
        self.add_view(EntryView(self.onboarding))
        self.add_view(ReviewView(self.onboarding))
        self.add_view(RecoveryView(self.onboarding))
        self.add_view(SignupView(self.store))
        await self.events.restore(self)
        # setup_hook вызывается после авторизации, до Gateway и не повторяется при reconnect.
        # При сбое регистрации прекращаем запуск, чтобы не обслуживать устаревшую схему.
        try:
            commands = await self.tree.sync(guild=discord.Object(id=self.config.guild_id))
        except Exception as error:
            raise UserError("Не удалось зарегистрировать команды. Проверьте доступ к Discord, "
                            "DISCORD_GUILD_ID и права приложения; затем перезапустите бота.") from error
        logger.info("Команды LaFamily зарегистрированы на сервере %s: %s", self.config.guild_id, len(commands))

    async def on_interaction(self, interaction):
        await answer_stale_draft_control(interaction)

    async def on_message(self, message):
        if not self.backups.restoring:
            await asyncio.gather(self.prices.handle(message),
                                 react_to_new_message(message, self.store, self.config.guild_id))

    async def on_raw_message_delete(self, payload):
        await self.deleted_cards(payload.guild_id, {payload.message_id})

    async def on_raw_bulk_message_delete(self, payload):
        await self.deleted_cards(payload.guild_id, payload.message_ids)

    async def deleted_cards(self, guild_id, message_ids):
        if not self.backups.restoring:
            await self.events.deleted(guild_id, message_ids)
        await self.portal_sync.deleted(guild_id, message_ids)

    async def on_raw_message_edit(self, payload):
        if not self.backups.restoring:
            await self.prices.handle_edit(payload)

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if not self.backups.restoring:
            await self.reaction_roles.handle(payload)

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if not self.backups.restoring:
            await self.reaction_roles.handle(payload, granting=False)

    async def on_ready(self):
        logger.info("LaFamily запущен: %s", self.user)
        if self.startup_notice:
            channel_id, content = self.startup_notice
            self.startup_notice = None
            try:
                channel = await self.fetch_channel(int(channel_id))
                await channel.send(content=content, allowed_mentions=discord.AllowedMentions.none())
            except Exception as error:
                log_error('Не удалось отправить результат восстановления БД', error)
        self.raffle_announcements.start()
        self.payout_publications.start()
        self.join_verification.start()
        self.backups.start()
        self.announcements.start()
        self.prices.queue.start()
        self.health.start()
        self.garden.start()
        try:
            await self.events.resume_publications(self)
        except Exception as error:
            log_error("Не удалось сверить карточки черновиков при подключении", error)
        self.portal_sync.start()
        await self.reaction_roles.upgrade_card()
        await self.menu.guide.sync()
        await self.release_updates.announce()

    async def on_error(self, event_method: str, *args, **kwargs):
        # Не выводим аргументы событий: они могут содержать приватные данные.
        error = sys.exception()
        if error is not None:
            log_error(f"Необработанная ошибка события {event_method}", error)

    async def close(self):
        await self.payout_publications.close()
        await self.join_verification.close()
        await self.raffle_announcements.close()
        await self.portal_sync.close()
        await self.garden.close()
        await self.health.close()
        await self.prices.queue.close()
        await self.backups.close()
        await self.announcements.close()
        self.events.close()
        await super().close()
