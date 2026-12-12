"""Общая SQLite, инициализация схемы, журнал изменений и транзакции Store."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from lafamily.modules.events.time import timestamp
from lafamily.storage.announcement_store import AnnouncementStore
from lafamily.storage.backup_store import BackupStore
from lafamily.storage.barn_store import BarnStore
from lafamily.storage.channel_store import ChannelStore
from lafamily.storage.event_settings_store import EventSettingsStore
from lafamily.storage.garden_store import GardenStore
from lafamily.storage.insights_store import InsightsStore
from lafamily.storage.jobs_store import JobsStore
from lafamily.storage.onboarding_store import OnboardingStore
from lafamily.storage.planning_store import PlanningStore
from lafamily.storage.portal_store import PortalStore
from lafamily.storage.price_delivery_store import PriceDeliveryStore
from lafamily.storage.price_dm_store import PriceDmStore
from lafamily.storage.price_store import PriceStore
from lafamily.storage.reaction_store import ReactionStore
from lafamily.storage.release_store import ReleaseStore
from lafamily.storage.report_store import ReportStore


class Store(
    EventSettingsStore,
    ReportStore,
    BarnStore,
    PriceStore,
    ReleaseStore,
    AnnouncementStore,
    ReactionStore,
    PortalStore,
    PriceDeliveryStore,
    PriceDmStore,
    InsightsStore,
    PlanningStore,
    JobsStore,
    BackupStore,
    ChannelStore,
    OnboardingStore,
    GardenStore,
):
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        # Схема сохранена от JS-версии. ID Discord остаются строками без потери точности.
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS release_deliveries (
                guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, version TEXT NOT NULL,
                state TEXT NOT NULL, message_id TEXT,
                PRIMARY KEY(guild_id, channel_id, version)
            );
            CREATE TABLE IF NOT EXISTS family_guide_posts (
                guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT, search_after TEXT,
                status TEXT NOT NULL CHECK(status IN ('target','active','retiring')),
                PRIMARY KEY(guild_id, channel_id)
            );
            CREATE TABLE IF NOT EXISTS release_settings (
                guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS release_publications (
                guild_id TEXT NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL,
                message_id TEXT, PRIMARY KEY(guild_id, version)
            );
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            PRAGMA busy_timeout = 5000;
            CREATE TABLE IF NOT EXISTS announcement_settings(guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS announcement_templates(
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL, name TEXT NOT NULL,
                channel_id TEXT NOT NULL, role_id TEXT NOT NULL, body TEXT NOT NULL, image_ref TEXT,
                UNIQUE(guild_id,name));
            CREATE TABLE IF NOT EXISTS announcement_schedules(
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL,
                template_id INTEGER NOT NULL REFERENCES announcement_templates(id), kind TEXT NOT NULL,
                starts_at TEXT, days TEXT, clock TEXT, enabled INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS announcement_attempts(
                schedule_id INTEGER NOT NULL REFERENCES announcement_schedules(id), starts_at TEXT NOT NULL,
                state TEXT NOT NULL, message_id TEXT, PRIMARY KEY(schedule_id,starts_at));
            CREATE TABLE IF NOT EXISTS recurring_notices(
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                channel_id TEXT NOT NULL, role_id TEXT NOT NULL, clock TEXT NOT NULL, days TEXT NOT NULL,
                body TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
                last_day TEXT, name TEXT);
            CREATE TABLE IF NOT EXISTS reaction_subscriptions(
                guild_id TEXT NOT NULL, player_id TEXT NOT NULL, emoji TEXT NOT NULL,
                PRIMARY KEY(guild_id,player_id));
            CREATE TABLE IF NOT EXISTS reaction_role_settings(
                guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, message_id TEXT NOT NULL,
                role_id TEXT NOT NULL, grant_emoji TEXT NOT NULL, revoke_emoji TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings (
                guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL,
                organizer_role_id TEXT NOT NULL, manager_role_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event_types (
                id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, name TEXT NOT NULL,
                points INTEGER NOT NULL CHECK(points BETWEEN 0 AND 1000000),
                active INTEGER NOT NULL DEFAULT 1, UNIQUE(guild_id, name)
            );
            CREATE TABLE IF NOT EXISTS report_drafts (
                request_id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, organizer_id TEXT NOT NULL,
                card_channel_id TEXT NOT NULL, message_id TEXT NOT NULL UNIQUE, expires_at REAL NOT NULL,
                draft_json TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0,
                pending_json TEXT NOT NULL DEFAULT '[]', needs_refresh INTEGER NOT NULL DEFAULT 0,
                UNIQUE(guild_id, organizer_id)
            );
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                organizer_id TEXT NOT NULL, type_name TEXT NOT NULL, points INTEGER NOT NULL,
                occurred_at TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL,
                cancelled_at TEXT, cancel_reason TEXT, channel_id TEXT NOT NULL, message_id TEXT
            );
            CREATE TABLE IF NOT EXISTS report_members (
                report_id INTEGER NOT NULL REFERENCES reports(id), user_id TEXT NOT NULL,
                PRIMARY KEY(report_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, actor_id TEXT NOT NULL,
                action TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS report_edit_audit_latest
                ON audit_log(guild_id, CASE WHEN json_valid(details) THEN json_extract(details, '$.id') END, id DESC)
                WHERE action='report.edited';
            CREATE INDEX IF NOT EXISTS report_week ON reports(guild_id, occurred_at);
            CREATE TABLE IF NOT EXISTS onboarding_settings (guild_id TEXT PRIMARY KEY, entry_id TEXT NOT NULL, review_id TEXT NOT NULL, role_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS onboarding_requests (message_id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, user_id TEXT NOT NULL, role_id TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS barn_settings (
                guild_id TEXT PRIMARY KEY, points INTEGER NOT NULL CHECK(points BETWEEN 0 AND 1000000)
            );
            CREATE TABLE IF NOT EXISTS barn_collections (
                report_id INTEGER PRIMARY KEY REFERENCES reports(id), amount INTEGER NOT NULL CHECK(amount > 0)
            );
            CREATE TABLE IF NOT EXISTS price_settings (
                guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS price_subscriptions (
                guild_id TEXT NOT NULL, user_id TEXT NOT NULL, item TEXT NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(guild_id, user_id, item)
            );
            CREATE TABLE IF NOT EXISTS price_alert_cursor (
                guild_id TEXT PRIMARY KEY, source_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS price_publications (
                source_id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                result_id TEXT, fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending', 'published', 'uncertain'))
            );
            CREATE TABLE IF NOT EXISTS settings_roles (
                guild_id TEXT NOT NULL REFERENCES settings(guild_id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('organizer', 'manager')),
                role_id TEXT NOT NULL,
                PRIMARY KEY(guild_id, kind, role_id)
            );
            -- Переносим ранее назначенные одиночные роли, не удаляя отчёты и настройки.
            INSERT OR IGNORE INTO settings_roles SELECT guild_id, 'organizer', organizer_role_id FROM settings;
            INSERT OR IGNORE INTO settings_roles SELECT guild_id, 'manager', manager_role_id FROM settings;
        """)
        self.init_database_backups()
        self.init_price_delivery()
        self.init_price_dms()
        self.init_onboarding()
        self.migrate_event_bonuses()
        self.init_insights()
        self.init_planning()
        self.init_portal()
        self.init_jobs()
        self.init_garden()
        if 'name' not in {row['name'] for row in self.db.execute('PRAGMA table_info(recurring_notices)')}:
            self.db.execute('ALTER TABLE recurring_notices ADD COLUMN name TEXT')
        # Старые подписки сохраняют прежний режим и защиту от повторных тегов.
        if 'threshold' not in {r['name'] for r in self.db.execute('PRAGMA table_info(price_subscriptions)')}:
            self.db.execute("ALTER TABLE price_subscriptions ADD COLUMN threshold TEXT NOT NULL DEFAULT 'max'")

    @contextmanager
    def transaction(self):
        """Отчёт, состав и журнал либо сохраняются вместе, либо откатываются целиком."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def audit(self, guild_id: str, actor_id: str, action: str, details: dict):
        # Параметры передаются отдельно от SQL: пользовательский ввод не становится запросом.
        self.db.execute(
            "INSERT INTO audit_log(guild_id, actor_id, action, details, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, actor_id, action, json.dumps(details, ensure_ascii=False), timestamp()),
        )

    def close(self):
        self.db.close()
