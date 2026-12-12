"""Сборы коровника и фиксированная награда."""

import re

from lafamily.errors import UserError
from lafamily.modules.events.time import timestamp


class BarnStore:
    def control_barn(self, guild_id: str):
        settings = self.db.execute('SELECT points FROM barn_settings WHERE guild_id=?', (guild_id,)).fetchone()
        history = self.db.execute("""
            SELECT r.id, r.channel_id, r.points, r.cancelled_at, r.occurred_at, c.amount, m.user_id
            FROM reports r JOIN barn_collections c ON c.report_id=r.id
            JOIN report_members m ON m.report_id=r.id
            WHERE r.guild_id=? ORDER BY r.id DESC LIMIT 25
        """, (guild_id,))
        return (settings['points'] if settings else None), [dict(item) for item in history]

    def _check_barn_reward(self, guild_id, expected):
        row = self.db.execute('SELECT points FROM barn_settings WHERE guild_id=?', (guild_id,)).fetchone()
        points = row['points'] if row else None
        if expected is not ... and points != expected:
            raise UserError('Награда изменилась. Проверьте сумму в обновлённом разделе.')
        return points

    def configure_barn(self, guild_id: str, actor_id: str, points: int, *, expected=...):
        self.validate_points(points)
        with self.transaction():
            self._check_barn_reward(guild_id, expected)
            self.db.execute("INSERT INTO barn_settings VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET points=excluded.points", (guild_id, points))
            self.audit(guild_id, actor_id, 'barn.settings.updated', {'points': points})

    def create_barn_collection(self, guild_id: str, actor_id: str, member_id: str, channel_id: str, request_id: str, amount: int, *, expected=...):
        # Сумма, отчёт и начисление записываются атомарно; повтор события не удваивает баллы.
        if type(amount) is not int or not 1 <= amount <= 1_000_000_000:
            raise UserError('Сумма должна быть от 1 до 1 000 000 000.')
        if not re.fullmatch(r'[0-9]{17,20}', member_id):
            raise UserError('Некорректный участник.')
        with self.transaction():
            existing = self.db.execute('SELECT id FROM reports WHERE guild_id=? AND request_id=?', (guild_id, request_id)).fetchone()
            if existing:
                return self.report(guild_id, existing['id'])
            self.ensure_channel_separation(guild_id, channel_id)
            points = self._check_barn_reward(guild_id, expected)
            if points is None:
                raise UserError('Администратору нужно сначала выполнить /коровник настройки и задать баллы за сбор.')
            now = timestamp()
            result = self.db.execute("""INSERT INTO reports
                (guild_id, request_id, organizer_id, type_name, points, occurred_at, note, created_at, channel_id)
                VALUES (?, ?, ?, 'Коровник — сбор', ?, ?, ?, ?, ?)""",
                (guild_id, request_id, actor_id, points, now, f'Собрано: ${amount:,}'.replace(',', ' '), now, channel_id))
            report_id = result.lastrowid
            self.db.execute('INSERT INTO report_members VALUES (?, ?)', (report_id, member_id))
            self.db.execute('INSERT INTO barn_collections VALUES (?, ?)', (report_id, amount))
            self.audit(guild_id, actor_id, 'barn.collected', {'id': report_id, 'member_id': member_id, 'amount': amount})
            return self.report(guild_id, report_id)
