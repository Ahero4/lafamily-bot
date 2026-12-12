"""Настройки каналов, ролей, видов МП и бонусов."""

from lafamily.errors import UserError


class EventSettingsStore:
    def migrate_event_bonuses(self):
        # Добавляем только отсутствующие колонки; старые начисления остаются прежними.
        columns = {
            "event_types": {"win_enabled": "INTEGER NOT NULL DEFAULT 0", "win_bonus": "INTEGER NOT NULL DEFAULT 0", "mvp_bonus": "INTEGER NOT NULL DEFAULT 0"},
            "reports": {"outcome": "TEXT NOT NULL DEFAULT ''", "win_bonus": "INTEGER NOT NULL DEFAULT 0", "mvp_id": "TEXT", "mvp_bonus": "INTEGER NOT NULL DEFAULT 0"},
        }
        with self.transaction():
            for table, additions in columns.items():
                existing = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in existing:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def configure_event_bonuses(self, guild_id, actor_id, type_id, win_enabled, win_bonus, mvp_bonus):
        self.validate_points(win_bonus)
        self.validate_points(mvp_bonus)
        with self.transaction():
            if not self.event_type(guild_id, type_id):
                raise UserError("Активный вид МП не найден.")
            self.db.execute("UPDATE event_types SET win_enabled=?, win_bonus=?, mvp_bonus=? WHERE guild_id=? AND id=?",
                            (int(win_enabled), win_bonus, mvp_bonus, guild_id, type_id))
            self.audit(guild_id, actor_id, "type.bonuses.updated", {"id": type_id, "win_enabled": win_enabled, "win_bonus": win_bonus, "mvp_bonus": mvp_bonus})

    def settings(self, guild_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
        if not row:
            return None
        settings = dict(row)
        for kind in ("organizer", "manager"):
            settings[f"{kind}_role_ids"] = [item["role_id"] for item in self.db.execute(
                "SELECT role_id FROM settings_roles WHERE guild_id=? AND kind=? ORDER BY role_id", (guild_id, kind))]
        return settings

    def configure(self, guild_id: str, actor_id: str, channel_id: str, organizer_role_id: str | list[str], manager_role_id: str | list[str], *, expected=...):
        # Строки поддерживаются для прежних настроек; новая форма передаёт списки.
        organizers = list(dict.fromkeys([organizer_role_id] if isinstance(organizer_role_id, str) else organizer_role_id))
        managers = list(dict.fromkeys([manager_role_id] if isinstance(manager_role_id, str) else manager_role_id))
        if not 1 <= len(organizers) <= 25 or not 1 <= len(managers) <= 25:
            raise UserError("Выберите от 1 до 25 ролей для организаторов и для руководства.")
        if guild_id in organizers or guild_id in managers:
            raise UserError("Нельзя назначить @everyone управляющей ролью.")
        with self.transaction():
            if expected is not ... and self.settings(guild_id) != expected:
                raise UserError('Настройки изменились. Обновите раздел.')
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""INSERT INTO settings VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
                organizer_role_id=excluded.organizer_role_id, manager_role_id=excluded.manager_role_id""",
                (guild_id, channel_id, organizers[0], managers[0]))
            self.db.execute("DELETE FROM settings_roles WHERE guild_id=?", (guild_id,))
            self.db.executemany("INSERT INTO settings_roles VALUES (?, ?, ?)",
                                [(guild_id, kind, role) for kind, roles in (("organizer", organizers), ("manager", managers)) for role in roles])
            self.audit(guild_id, actor_id, "settings.updated", {
                "channel_id": channel_id, "organizer_role_ids": organizers, "manager_role_ids": managers,
            })

    def _check_report_config(self, guild_id, expected_config):
        # Панель портала подтверждает ставки, канал и управляющие роли одним снимком.
        # Проверяем его под BEGIN IMMEDIATE после всех ожиданий Discord.
        if expected_config is not None and (self.settings(guild_id) != expected_config['settings']
                                            or self.types(guild_id) != expected_config['kinds']):
            raise UserError('Настройки или ставки МП изменились. Обновите раздел.')

    def set_type(self, guild_id: str, actor_id: str, name: str, points: int | None = None,
                 win_bonus: int | None = None, mvp_bonus: int | None = None, *, expected_config=None):
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise UserError("Название МП должно содержать от 1 до 80 символов.")
        for value in (points, win_bonus, mvp_bonus):
            if value is not None:
                self.validate_points(value)
        with self.transaction():
            self._check_report_config(guild_id, expected_config)
            # Обновляем тот же вид; пропущенные ставки сохраняются, явный 0 отключает бонус.
            previous = self.db.execute("SELECT * FROM event_types WHERE guild_id=? AND name=?",
                                       (guild_id, name)).fetchone()
            if previous is None and points is None:
                raise UserError("Для нового вида МП укажите базовые очки.")
            base = points if points is not None else previous["points"]
            win = win_bonus if win_bonus is not None else (previous["win_bonus"] if previous else 0)
            mvp = mvp_bonus if mvp_bonus is not None else (previous["mvp_bonus"] if previous else 0)
            enabled = int(win > 0) if win_bonus is not None else (previous["win_enabled"] if previous else 0)
            self.db.execute("""INSERT INTO event_types(guild_id, name, points, win_enabled, win_bonus, mvp_bonus)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(guild_id, name) DO UPDATE SET
                points=excluded.points, win_enabled=excluded.win_enabled,
                win_bonus=excluded.win_bonus, mvp_bonus=excluded.mvp_bonus, active=1""",
                (guild_id, name, base, enabled, win, mvp))
            self.audit(guild_id, actor_id, "type.updated",
                       {"name": name, "points": base, "win_bonus": win, "mvp_bonus": mvp, "win_enabled": enabled})
            return dict(self.db.execute("SELECT * FROM event_types WHERE guild_id=? AND name=?",
                                        (guild_id, name)).fetchone())

    @staticmethod
    def validate_points(points: int):
        if type(points) is not int or not 0 <= points <= 1_000_000:
            raise UserError("Очки: целое число от 0 до 1000000.")

    def types(self, guild_id: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM event_types WHERE guild_id=? AND active=1 ORDER BY name", (guild_id,))
        return [dict(row) for row in rows]

    def event_type(self, guild_id: str, type_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM event_types WHERE guild_id=? AND id=? AND active=1", (guild_id, type_id)).fetchone()
        return dict(row) if row else None

    def disable_type(self, guild_id: str, actor_id: str, type_id: int, *, expected_config=None):
        with self.transaction():
            self._check_report_config(guild_id, expected_config)
            result = self.db.execute("UPDATE event_types SET active=0 WHERE guild_id=? AND id=? AND active=1", (guild_id, type_id))
            if not result.rowcount:
                raise UserError("Активный вид МП не найден.")
            self.audit(guild_id, actor_id, "type.disabled", {"id": type_id})
