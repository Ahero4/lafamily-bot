"""Черновики, отчёты, изменение состава и подсчёт баллов."""

import json
import re
from dataclasses import asdict
from time import time

from lafamily.errors import UserError
from lafamily.modules.events.models import DIRECT_REPORT_REQUEST_PREFIX, Draft
from lafamily.modules.events.time import timestamp


REPORT_EDIT_FIELDS = ("type_name", "occurred_at", "note", "points", "outcome", "win_bonus",
                      "mvp_id", "mvp_bonus", "members")


class ReportStore:
    def begin_report_draft(self, draft: Draft, card_channel_id: str, message_id: str, expires_at: float,
                           *, needs_refresh: bool = False):
        self.db.execute("""INSERT INTO report_drafts
            (request_id, guild_id, organizer_id, card_channel_id, message_id, expires_at, draft_json, needs_refresh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, organizer_id) DO UPDATE SET
                request_id=excluded.request_id, card_channel_id=excluded.card_channel_id,
                message_id=excluded.message_id, expires_at=excluded.expires_at, draft_json=excluded.draft_json,
                page=0, revision=0, pending_json='[]', needs_refresh=excluded.needs_refresh""",
            (draft.request_id, draft.guild_id, draft.organizer_id, card_channel_id, message_id,
             expires_at, json.dumps(asdict(draft), ensure_ascii=False), needs_refresh))

    def update_report_draft(self, draft: Draft, page: int, revision: int, pending: list[str], needs_refresh: bool):
        result = self.db.execute("""UPDATE report_drafts
            SET draft_json=?, page=?, revision=?, pending_json=?, needs_refresh=?
            WHERE guild_id=? AND request_id=?""",
            (json.dumps(asdict(draft), ensure_ascii=False), page, revision, json.dumps(pending),
             needs_refresh, draft.guild_id, draft.request_id))
        if not result.rowcount:
            raise UserError("Черновик уже закрыт или заменён новым.")

    def delete_report_draft(self, guild_id: str, request_id: str) -> bool:
        result = self.db.execute('DELETE FROM report_drafts WHERE guild_id=? AND request_id=?', (guild_id, request_id))
        return bool(result.rowcount)

    def clear_report_drafts(self, guild_id: str):
        self.db.execute('DELETE FROM report_drafts WHERE guild_id=?', (guild_id,))

    def open_report_drafts(self, guild_id: str) -> list[dict]:
        with self.transaction():
            prefix = DIRECT_REPORT_REQUEST_PREFIX
            self.db.execute("""DELETE FROM report_drafts WHERE guild_id=? AND
                ((expires_at<=? AND substr(request_id,1,?)<>?)
                    OR request_id IN (SELECT request_id FROM reports WHERE guild_id=?))""",
                (guild_id, time(), len(prefix), prefix, guild_id))
            rows = self.db.execute("""SELECT card_channel_id, message_id, expires_at, draft_json, page,
                revision, pending_json, needs_refresh FROM report_drafts WHERE guild_id=?""", (guild_id,))
            drafts = []
            for row in rows:
                entry = dict(row)
                entry['draft'] = Draft(**json.loads(entry.pop('draft_json')))
                entry['pending'] = json.loads(entry.pop('pending_json'))
                entry['needs_refresh'] = bool(entry['needs_refresh'])
                drafts.append(entry)
            return drafts

    def report_number_by_request(self, guild_id: str, request_id: str) -> int | None:
        row = self.db.execute('SELECT id FROM reports WHERE guild_id=? AND request_id=?',
                              (guild_id, request_id)).fetchone()
        return row['id'] if row else None

    def create_report(self, draft: Draft, *, require_open_draft: bool = False, expected_config=None) -> dict:
        with self.transaction():
            # Ключ черновика защищает от повторного начисления при повторном подтверждении.
            existing = self.report_number_by_request(draft.guild_id, draft.request_id)
            if existing is not None:
                return self.report(draft.guild_id, existing)
            if require_open_draft and not self.db.execute("""SELECT 1 FROM report_drafts
                    WHERE guild_id=? AND request_id=? AND (? OR expires_at>?)""",
                    (draft.guild_id, draft.request_id, draft.is_direct, time())).fetchone():
                raise UserError("Черновик истёк, закрыт или заменён новым.")
            # Настройки могли измениться во время сетевой проверки состава.
            # Повторная проверка и запись выполняются в одной транзакции.
            self._check_report_config(draft.guild_id, expected_config)
            if expected_config is not None and (expected_config['settings'] or {}).get('channel_id') != draft.channel_id:
                raise UserError('Канал отчётов изменился. Обновите раздел.')
            self.ensure_channel_separation(draft.guild_id, draft.channel_id)
            if draft.enforce_duplicates:
                key, matches = self.duplicate_report_key(draft)
                if matches and draft.duplicate_ack != key:
                    raise UserError('Найдены похожие отчёты: '+', '.join(f'#{n}' for n in matches)+
                                    '. Проверьте их и нажмите «Разрешить похожий отчёт», затем подтвердите ещё раз.')
            if not self.event_type(draft.guild_id, draft.type_id):
                raise UserError("Этот вид МП отключён. Создайте новый отчёт.")
            members = list(dict.fromkeys(draft.members))
            if not 1 <= len(members) <= 100 or any(not re.fullmatch(r"[0-9]{17,20}", member) for member in members):
                raise UserError("В отчёте должно быть от 1 до 100 участников с корректными Discord ID.")
            self.validate_points(draft.points)
            self.validate_points(draft.win_bonus)
            self.validate_points(draft.mvp_bonus)
            if draft.outcome not in ("", "win", "no_win"):
                raise UserError("Неизвестный итог события.")
            if draft.win_bonus and draft.outcome != "win":
                raise UserError("Бонус победы доступен только при победе.")
            if draft.mvp_id and (draft.mvp_id not in members or draft.mvp_bonus <= 0):
                raise UserError("MVP должен быть участником состава, а награда MVP — настроена.")
            # Ставка берётся из показанного организатору черновика и больше не меняется.
            result = self.db.execute("""INSERT INTO reports
                (guild_id, request_id, organizer_id, type_name, points, occurred_at, note, created_at, channel_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                draft.guild_id, draft.request_id, draft.organizer_id, draft.type_name, draft.points + draft.win_bonus,
                draft.occurred_at, draft.note, timestamp(), draft.channel_id,
            ))
            report_id = result.lastrowid
            self.db.execute("UPDATE reports SET outcome=?, win_bonus=?, mvp_id=?, mvp_bonus=? WHERE id=?",
                            (draft.outcome, draft.win_bonus, draft.mvp_id, draft.mvp_bonus if draft.mvp_id else 0, report_id))
            self.db.executemany("INSERT INTO report_members VALUES (?, ?)", [(report_id, member) for member in members])
            self.audit(draft.guild_id, draft.organizer_id, "report.created", {"id": report_id, "members": members})
            if require_open_draft:
                self.delete_report_draft(draft.guild_id, draft.request_id)
            return self.report(draft.guild_id, report_id)

    def report(self, guild_id: str, report_id: int) -> dict:
        row = self.db.execute("SELECT * FROM reports WHERE guild_id=? AND id=?", (guild_id, report_id)).fetchone()
        if row is None:
            raise UserError("Отчёт не найден.")
        report = dict(row)
        report["members"] = [row["user_id"] for row in self.db.execute(
            "SELECT user_id FROM report_members WHERE report_id=? ORDER BY user_id", (report_id,))]
        barn = self.db.execute('SELECT amount FROM barn_collections WHERE report_id=?', (report_id,)).fetchone()
        if barn:
            report['barn_amount'] = barn['amount']
            return report
        edit = self.db.execute("""SELECT details FROM audit_log
            WHERE guild_id=? AND action='report.edited'
            AND CASE WHEN json_valid(details) THEN json_extract(details, '$.id') END=?
            ORDER BY id DESC LIMIT 1""", (guild_id, report_id)).fetchone()
        if edit:
            details = json.loads(edit['details'])
            before, after = details.get('before'), details.get('after')
            if isinstance(before, dict) and isinstance(after, dict) and all(
                field in before and field in after for field in REPORT_EDIT_FIELDS
            ):
                report['last_edit'] = {'before': before, 'after': after}
        return report

    @staticmethod
    def require_editable_report(report: dict):
        if "barn_amount" in report:
            raise UserError("Команда редактирует только отчёты МП. Ошибочный сбор отмените через /мп отменить.")
        if report["cancelled_at"]:
            raise UserError("Отменённый отчёт нельзя редактировать.")

    @classmethod
    def validate_report_edit(cls, report: dict, updated: dict):
        cls.require_editable_report(report)
        members = updated["members"]
        if not 1 <= len(members) <= 100 or len(set(members)) != len(members) or any(
            not re.fullmatch(r"[0-9]{17,20}", member) for member in members
        ):
            raise UserError("В отчёте должно быть от 1 до 100 разных участников с корректными Discord ID.")
        cls.validate_points(updated["points"] - updated["win_bonus"])
        cls.validate_points(updated["win_bonus"])
        cls.validate_points(updated["mvp_bonus"])
        if updated["outcome"] not in ("", "win", "no_win"):
            raise UserError("Неизвестный итог события.")
        if updated["win_bonus"] and updated["outcome"] != "win":
            raise UserError("Бонус победы доступен только при победе.")
        if updated["mvp_id"] and (updated["mvp_id"] not in members or not updated["mvp_bonus"]):
            raise UserError("MVP должен быть в составе, а его бонус — больше нуля.")
        if updated["mvp_bonus"] and not updated["mvp_id"]:
            raise UserError("Для бонуса MVP выберите участника.")
        if updated["note"] != report["note"] and len(updated["note"]) > 300:
            raise UserError("Примечание должно содержать не более 300 символов.")
        if all(report[field] == updated[field] for field in REPORT_EDIT_FIELDS):
            raise UserError("Укажите хотя бы одно изменение отчёта.")

    def edit_report(self, guild_id: str, actor_id: str, report_id: int, expected: dict, proposed: dict,
                    *, expected_config=None) -> dict:
        with self.transaction():
            self._check_report_config(guild_id, expected_config)
            report = self.report(guild_id, report_id)
            self.require_editable_report(report)
            before = {field: report[field] for field in REPORT_EDIT_FIELDS}
            if any(before[field] != expected[field] for field in REPORT_EDIT_FIELDS):
                raise UserError("Отчёт изменился после предпросмотра. Откройте /мп редактировать заново.")
            after = {field: proposed[field] for field in REPORT_EDIT_FIELDS}
            after["members"] = sorted(after["members"])
            self.validate_report_edit(report, after)
            self.db.execute("""UPDATE reports SET type_name=?, occurred_at=?, note=?, points=?,
                outcome=?, win_bonus=?, mvp_id=?, mvp_bonus=? WHERE guild_id=? AND id=?""",
                (after["type_name"], after["occurred_at"], after["note"], after["points"], after["outcome"],
                 after["win_bonus"], after["mvp_id"], after["mvp_bonus"], guild_id, report_id))
            if before["members"] != after["members"]:
                self._update_edited_report_members(guild_id, report_id, before["members"], after["members"])
            self.audit(guild_id, actor_id, "report.edited", {"id": report_id, "before": before, "after": after})
            return self.report(guild_id, report_id)

    def _update_edited_report_members(self, guild_id: str, report_id: int, before: list[str], after: list[str]):
        member_count = """SELECT COUNT(DISTINCT m.user_id) FROM reports r
            JOIN report_members m ON m.report_id=r.id WHERE r.guild_id=?"""
        old_count = self.db.execute(member_count, (guild_id,)).fetchone()[0]
        self.db.executemany("DELETE FROM report_members WHERE report_id=? AND user_id=?",
                            [(report_id, member) for member in set(before) - set(after)])
        self.db.executemany("INSERT INTO report_members VALUES (?, ?)",
                            [(report_id, member) for member in set(after) - set(before)])
        new_count = self.db.execute(member_count, (guild_id,)).fetchone()[0]
        if new_count < old_count:
            # Сохраняем уже наблюдавшуюся отметку и прежний необъяснённый дефицит.
            self.db.execute("""UPDATE health_baseline SET members=CASE
                WHEN members>? THEN members-? ELSE MIN(members, ?) END WHERE guild_id=?""",
                (old_count, old_count - new_count, new_count, guild_id))

    def attach_message(self, guild_id: str, report_id: int, message_id: str):
        self.db.execute("UPDATE reports SET message_id=? WHERE guild_id=? AND id=?", (message_id, guild_id, report_id))

    def cancel_report(self, guild_id: str, actor_id: str, report_id: int, reason: str, *,
                      expected: dict | None = None, expected_config=None) -> dict:
        if not reason.strip() or len(reason) > 300:
            raise UserError("Укажите причину отмены от 1 до 300 символов.")
        with self.transaction():
            self._check_report_config(guild_id, expected_config)
            report = self.report(guild_id, report_id)
            if report["cancelled_at"]:
                # Повтор команды восстанавливает публикацию, не меняя причину, очки и журнал.
                return report
            fields = REPORT_EDIT_FIELDS if expected_config is not None else (
                "members", "points", "mvp_id", "mvp_bonus", "occurred_at")
            if expected is not None and any(expected[field] != report[field] for field in fields):
                raise UserError("Состав, дата или начисления отчёта изменились. Откройте /мп отменить заново.")
            self.db.execute("UPDATE reports SET cancelled_at=?, cancel_reason=? WHERE id=?", (timestamp(), reason, report_id))
            self.audit(guild_id, actor_id, "report.cancelled", {"id": report_id, "reason": reason})
            return self.report(guild_id, report_id)

    def statistics(self, guild_id: str, period: tuple[str, str], user_id: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
        # Нет отдельного изменяемого баланса: статистика всегда согласована с отчётами.
        rows = self.db.execute("""SELECT m.user_id, SUM(r.points + CASE WHEN m.user_id=r.mvp_id THEN r.mvp_bonus ELSE 0 END) AS points, COUNT(*) AS events
            FROM reports r JOIN report_members m ON m.report_id=r.id
            WHERE r.guild_id=? AND r.cancelled_at IS NULL AND r.occurred_at>=? AND r.occurred_at<?
            AND (? IS NULL OR m.user_id=?) GROUP BY m.user_id
            ORDER BY points DESC, events DESC, m.user_id LIMIT ? OFFSET ?""",
            (guild_id, *period, user_id, user_id, limit, offset))
        return [dict(row) for row in rows]

    def points_summary(self, guild_id: str, period: tuple[str, str], limit: int = 20, offset: int = 0) -> list[dict]:
        """Одна строка на участника: очки за всё время и за выбранную неделю."""
        # Период ограничивает только недельную колонку: участники прошлых недель тоже видны.
        # Отменённые отчёты исключаются из обеих колонок, данные других серверов не попадают в результат.
        rows = self.db.execute("""SELECT m.user_id, SUM(r.points + CASE WHEN m.user_id=r.mvp_id THEN r.mvp_bonus ELSE 0 END) AS total_points,
            SUM(CASE WHEN r.occurred_at>=? AND r.occurred_at<? THEN r.points + CASE WHEN m.user_id=r.mvp_id THEN r.mvp_bonus ELSE 0 END ELSE 0 END) AS week_points
            FROM reports r JOIN report_members m ON m.report_id=r.id
            WHERE r.guild_id=? AND r.cancelled_at IS NULL
            GROUP BY m.user_id ORDER BY total_points DESC, week_points DESC, m.user_id
            LIMIT ? OFFSET ?""", (*period, guild_id, limit, offset))
        return [dict(row) for row in rows]
