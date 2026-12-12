"""Черновики премий по рангам и подтверждения ознакомления с выдачей."""

import json

from lafamily.errors import UserError
from lafamily.modules.events.models import DIRECT_REPORT_REQUEST_PREFIX
from lafamily.modules.events.payout_calculation import MAX_RANK_THRESHOLD, RANKS, validate_payout_bank
from lafamily.modules.events.time import timestamp


class RankedPayoutStore:
    def init_ranked_payouts(self):
        with self.transaction():
            columns = {
                "ranked": "INTEGER NOT NULL DEFAULT 0",
                "revision": "INTEGER NOT NULL DEFAULT 0",
                "draft_channel_id": "TEXT",
                "draft_message_id": "TEXT",
                "rank6_min_mp": "INTEGER",
                "rank6_min_points": "INTEGER",
                "creation_bank": "INTEGER",
                "post_revision": "INTEGER NOT NULL DEFAULT 0",
            }
            existing = {row["name"] for row in self.db.execute("PRAGMA table_info(payout_sheets)")}
            for name, definition in columns.items():
                if name not in existing:
                    self.db.execute(f"ALTER TABLE payout_sheets ADD COLUMN {name} {definition}")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_notice_channels (
                    guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_notices (
                    guild_id TEXT NOT NULL, sheet_id INTEGER NOT NULL, user_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL, search_after TEXT, message_id TEXT, acknowledged_at TEXT,
                    PRIMARY KEY (guild_id, sheet_id, user_id)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_posts (
                    guild_id TEXT NOT NULL, sheet_id INTEGER NOT NULL, channel_id TEXT NOT NULL,
                    part INTEGER NOT NULL, search_after TEXT NOT NULL, message_id TEXT,
                    rendered_revision INTEGER NOT NULL DEFAULT -1, render_retry_after REAL DEFAULT 0,
                    PRIMARY KEY (guild_id, sheet_id, channel_id, part)
                )
            """)

            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_rank_sync (
                    guild_id TEXT NOT NULL, sheet_id INTEGER NOT NULL, user_id TEXT NOT NULL,
                    rank INTEGER NOT NULL CHECK (rank IN (5, 6)),
                    outcome TEXT NOT NULL DEFAULT 'pending' CHECK (outcome IN ('pending', 'applied', 'skipped')),
                    PRIMARY KEY (guild_id, sheet_id, user_id)
                )
            """)

            post_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(payout_posts)")}
            if "rendered_revision" not in post_columns:
                self.db.execute("ALTER TABLE payout_posts ADD COLUMN rendered_revision INTEGER NOT NULL DEFAULT -1")
            if "render_retry_after" not in post_columns:
                self.db.execute("ALTER TABLE payout_posts ADD COLUMN render_retry_after REAL DEFAULT 0")

            self._backfill_draft_mp_counts()

    def _payout_mp_counts(self, guild_id, period):
        return {
            row["user_id"]: row["mp_count"]
            for row in self.db.execute("""
                SELECT m.user_id, COUNT(*) AS mp_count
                FROM reports r JOIN report_members m ON m.report_id=r.id
                WHERE r.guild_id=:guild_id AND r.cancelled_at IS NULL
                    AND r.occurred_at>=:start AND r.occurred_at<:end
                    AND substr(r.request_id, 1, length(:prefix))=:prefix
                GROUP BY m.user_id
            """, {"guild_id": guild_id, "start": period[0], "end": period[1],
                  "prefix": DIRECT_REPORT_REQUEST_PREFIX})
        }

    def _backfill_draft_mp_counts(self):
        drafts = self.db.execute("""
            SELECT guild_id, id, start_at, end_at, rows_json FROM payout_sheets
            WHERE ranked=1 AND state='prepared' AND EXISTS (
                SELECT 1 FROM json_each(rows_json) WHERE json_extract(value, '$.mp_count') IS NULL
            )
        """).fetchall()
        counts_by_period = {}
        for draft in drafts:
            period = (draft["start_at"], draft["end_at"])
            key = (draft["guild_id"], *period)
            if key not in counts_by_period:
                counts_by_period[key] = self._payout_mp_counts(draft["guild_id"], period)
            counts = counts_by_period[key]
            rows = json.loads(draft["rows_json"])
            for row in rows:
                if row.get("mp_count") is None:
                    row["mp_count"] = counts.get(row["user_id"], 0)
            self.db.execute("UPDATE payout_sheets SET rows_json=? WHERE guild_id=? AND id=?",
                            (json.dumps(rows), draft["guild_id"], draft["id"]))

    def _queue_payout_rank_sync(self, sheet):
        """Вызывается в транзакции первого перехода ведомости в статус «Выплачена»."""
        self.db.executemany("""
            INSERT INTO payout_rank_sync (guild_id, sheet_id, user_id, rank)
            VALUES (?, ?, ?, ?)
        """, [
            (sheet['guild_id'], sheet['id'], row['user_id'], row['rank'])
            for row in sheet['rows'] if not row['excluded'] and row['rank'] in RANKS
        ])

    def pending_payout_rank_sync(self, guild_id, number):
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            if not sheet['ranked'] or sheet['state'] != 'paid':
                return []
            # Более поздняя выплаченная неделя определяет ранг даже до первой попытки назначить роль.
            self.db.execute("""
                UPDATE payout_rank_sync AS job SET outcome='skipped'
                WHERE guild_id=? AND sheet_id=? AND outcome='pending' AND EXISTS (
                    SELECT 1 FROM payout_sheets AS newer, json_each(newer.rows_json) AS member
                    WHERE newer.guild_id=job.guild_id AND newer.ranked=1 AND newer.state='paid'
                        AND (newer.start_at>? OR (newer.start_at=? AND newer.id>job.sheet_id))
                        AND json_extract(member.value, '$.user_id')=job.user_id
                        AND json_extract(member.value, '$.excluded')=0
                        AND json_extract(member.value, '$.rank') IN (5, 6)
                )
            """, (guild_id, number, sheet['start_at'], sheet['start_at']))
            return [dict(row) for row in self.db.execute("""
                SELECT user_id, rank FROM payout_rank_sync
                WHERE guild_id=? AND sheet_id=? AND outcome='pending'
                ORDER BY user_id
            """, (guild_id, number))]

    def finish_payout_rank_sync(self, guild_id, number, user_id, outcome):
        if outcome not in ('applied', 'skipped'):
            raise ValueError('Недопустимый результат назначения ранга.')
        return bool(self.db.execute("""
            UPDATE payout_rank_sync SET outcome=?
            WHERE guild_id=? AND sheet_id=? AND user_id=? AND outcome='pending'
        """, (outcome, guild_id, number, user_id)).rowcount)

    def _previous_payout_ranks(self, guild_id, before, user_ids):
        missing = set(user_ids)
        ranks = {}
        if not missing:
            return ranks
        for sheet in self.db.execute("""
            SELECT rows_json FROM payout_sheets
            WHERE guild_id=? AND ranked=1 AND state IN ('approved','paid') AND end_at<=?
            ORDER BY start_at DESC, id DESC
        """, (guild_id, before)):
            for row in json.loads(sheet["rows_json"]):
                user_id = row["user_id"]
                if user_id in missing and row["rank"] in RANKS and not row["excluded"]:
                    ranks[user_id] = row["rank"]
                    missing.remove(user_id)
            if not missing:
                break
        return ranks

    def create_ranked_payout(self, guild_id, actor_id, request_id, period, bank, channel_id,
                             *, rank6_min_mp=None, rank6_min_points=None):
        validate_payout_bank(bank)
        for threshold in (rank6_min_mp, rank6_min_points):
            if threshold is not None and (type(threshold) is not int or not 0 <= threshold <= MAX_RANK_THRESHOLD):
                raise UserError("Порог 6-го ранга: целое число от 0 до 1 000 000 000.")
        with self.transaction():
            existing = self.db.execute("""
                SELECT id, ranked, draft_channel_id, rank6_min_mp, rank6_min_points
                FROM payout_sheets WHERE guild_id=? AND request_id=?
            """, (guild_id, request_id)).fetchone()
            if existing:
                if (not existing["ranked"] or existing["draft_channel_id"] != channel_id
                        or (existing["rank6_min_mp"], existing["rank6_min_points"]) != (rank6_min_mp, rank6_min_points)):
                    raise UserError("Этот запрос уже использован для другой ведомости.")
                return self.payout_sheet(guild_id, existing["id"])
            self.ensure_channel_separation(guild_id, channel_id)
            pending = self.db.execute("""
                SELECT id FROM payout_sheets WHERE guild_id=? AND actor_id=? AND start_at=? AND end_at=?
                    AND COALESCE(creation_bank, bank)=? AND draft_channel_id=?
                    AND ranked=1 AND state='prepared' AND draft_message_id IS NULL
                    AND rank6_min_mp IS ? AND rank6_min_points IS ?
                ORDER BY id DESC LIMIT 1
            """, (guild_id, actor_id, *period, bank, channel_id, rank6_min_mp, rank6_min_points)).fetchone()
            if pending:
                return self.payout_sheet(guild_id, pending["id"])
            participants = [row for row in self.statistics(guild_id, period, limit=-1) if row["points"] > 0]
            if not participants:
                raise UserError("За выбранную неделю нет положительных баллов.")
            counts = self._payout_mp_counts(guild_id, period)
            if rank6_min_mp is None and rank6_min_points is None:
                ranks = self._previous_payout_ranks(guild_id, period[0], (row["user_id"] for row in participants))
            else:
                minimum_mp, minimum_points = rank6_min_mp or 0, rank6_min_points or 0
                ranks = {
                    row["user_id"]: 6 if counts.get(row["user_id"], 0) >= minimum_mp
                                    and row["points"] >= minimum_points else 5
                    for row in participants
                }
            rows = [
                dict(user_id=row["user_id"], points=row["points"], mp_count=counts.get(row["user_id"], 0),
                     rank=ranks.get(row["user_id"]), excluded=False, amount=None)
                for row in participants
            ]
            number = self.db.execute("""
                INSERT INTO payout_sheets
                    (guild_id, actor_id, request_id, start_at, end_at, bank, rows_json, created_at,
                     ranked, draft_channel_id, rank6_min_mp, rank6_min_points, creation_bank)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """, (guild_id, actor_id, request_id, *period, bank, json.dumps(rows), timestamp(),
                  channel_id, rank6_min_mp, rank6_min_points, bank)).lastrowid
            self.audit(guild_id, actor_id, "payout.prepared", {
                "id": number, "bank": bank, "ranked": True,
                "rank6_min_mp": rank6_min_mp, "rank6_min_points": rank6_min_points,
            })
            return self.payout_sheet(guild_id, number)

    def bind_payout_draft(self, guild_id, number, channel_id, message_id):
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            if (not sheet["ranked"] or sheet["draft_channel_id"] != channel_id
                    or sheet["draft_message_id"] not in (None, message_id)):
                raise UserError("Это сообщение не относится к черновику ведомости.")
            self.db.execute(
                "UPDATE payout_sheets SET draft_message_id=? WHERE guild_id=? AND id=?",
                (message_id, guild_id, number),
            )
            return self.payout_sheet(guild_id, number)

    def get_payout_post(self, guild_id, number, channel_id, part):
        return self.db.execute("""
            SELECT search_after, message_id, rendered_revision FROM payout_posts
            WHERE guild_id=? AND sheet_id=? AND channel_id=? AND part=?
        """, (guild_id, number, channel_id, part)).fetchone()

    def claim_payout_post(self, guild_id, number, channel_id, part, search_after):
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            allowed = (sheet['state'] == 'prepared' and sheet['draft_channel_id'] == channel_id
                       if part == 0 else sheet['state'] in ('approved', 'paid'))
            if not sheet['ranked'] or not allowed:
                raise UserError('Ведомость не готова к публикации.')
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""
                INSERT OR IGNORE INTO payout_posts (guild_id, sheet_id, channel_id, part, search_after)
                VALUES (?, ?, ?, ?, ?)
            """, (guild_id, number, channel_id, part, search_after))
            return dict(self.get_payout_post(guild_id, number, channel_id, part))

    def bind_payout_post(self, guild_id, number, channel_id, part, message_id):
        with self.transaction():
            row = self.get_payout_post(guild_id, number, channel_id, part)
            if row is None or row['message_id'] not in (None, message_id):
                raise UserError('Сообщение не относится к этой публикации ведомости.')
            self.db.execute("""
                UPDATE payout_posts SET message_id=? WHERE guild_id=? AND sheet_id=? AND channel_id=? AND part=?
            """, (message_id, guild_id, number, channel_id, part))

    def pending_payout_post_renders(self, guild_id, now, limit=20):
        return [dict(row) for row in self.db.execute("""
            SELECT p.guild_id, p.sheet_id, p.channel_id, p.part, p.message_id
            FROM payout_posts p
            JOIN payout_sheets s ON s.guild_id=p.guild_id AND s.id=p.sheet_id
            WHERE p.guild_id=? AND p.part>0 AND p.message_id IS NOT NULL AND p.render_retry_after<=?
                AND s.ranked=1 AND s.state IN ('approved', 'paid') AND p.rendered_revision<s.post_revision
            ORDER BY p.render_retry_after, p.sheet_id, p.channel_id, p.part
            LIMIT ?
        """, (guild_id, now, limit))]

    def mark_payout_post_rendered(self, guild_id, number, channel_id, part, message_id, revision):
        self.db.execute("""
            UPDATE payout_posts SET rendered_revision=MAX(rendered_revision, ?), render_retry_after=0
            WHERE guild_id=? AND sheet_id=? AND channel_id=? AND part=? AND message_id=?
        """, (revision, guild_id, number, channel_id, part, message_id))

    def defer_payout_post_render(self, guild_id, number, channel_id, part, message_id, retry_after):
        # NULL оставляет привязку к удалённой или чужой карточке и прекращает автообновление.
        self.db.execute("""
            UPDATE payout_posts SET render_retry_after=?
            WHERE guild_id=? AND sheet_id=? AND channel_id=? AND part=? AND message_id=?
        """, (retry_after, guild_id, number, channel_id, part, message_id))

    def move_pending_payout_notice(self, guild_id, number, user_id, previous_channel_id, channel_id, search_after):
        with self.transaction():
            notice = self.get_payout_notice(guild_id, number, user_id)
            if (not notice or notice['message_id'] or notice['channel_id'] != previous_channel_id
                    or self.payout_notice_channel(guild_id) != channel_id):
                raise UserError('Канал выплаты изменился. Повторите выбор игрока.')
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""
                UPDATE payout_notices SET channel_id=?, search_after=? WHERE guild_id=? AND sheet_id=? AND user_id=?
            """, (channel_id, search_after, guild_id, number, user_id))
            return self.get_payout_notice(guild_id, number, user_id)

    def edit_ranked_payout(self, guild_id, actor_id, number, revision, user_id, action):
        if action not in ("5", "6", "exclude", "restore"):
            raise UserError("Недопустимое действие в ведомости.")
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            if not sheet["ranked"] or sheet["state"] != "prepared":
                raise UserError("Изменить можно только черновик ведомости.")
            self._check_payout_revision(sheet, revision)
            row = next((member for member in sheet["rows"] if member["user_id"] == user_id), None)
            if row is None:
                raise UserError("Этого игрока нет в ведомости.")
            before = dict(row)
            if action in ("5", "6"):
                row["rank"] = int(action)
            else:
                row["excluded"] = action == "exclude"
            if row == before:
                return sheet
            self.db.execute(
                "UPDATE payout_sheets SET rows_json=?, revision=revision+1 WHERE guild_id=? AND id=?",
                (json.dumps(sheet["rows"]), guild_id, number),
            )
            self.audit(guild_id, actor_id, "payout.draft_edited",
                       {"id": number, "user_id": user_id, "action": action})
            return self.payout_sheet(guild_id, number)

    def change_ranked_payout_bank(self, guild_id, actor_id, number, revision, bank):
        validate_payout_bank(bank)
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            if not sheet["ranked"] or sheet["state"] != "prepared":
                raise UserError("Банк можно изменить только в черновике ведомости.")
            self._check_payout_revision(sheet, revision)
            if sheet["bank"] == bank:
                return sheet
            self.db.execute(
                """UPDATE payout_sheets SET creation_bank=COALESCE(creation_bank, bank),
                   bank=?, revision=revision+1 WHERE guild_id=? AND id=?""",
                (bank, guild_id, number),
            )
            self.audit(guild_id, actor_id, "payout.bank_changed",
                       {"id": number, "old_bank": sheet["bank"], "new_bank": bank})
            return self.payout_sheet(guild_id, number)

    @staticmethod
    def _check_payout_revision(sheet, revision):
        if revision != sheet["revision"]:
            raise UserError("Ведомость изменилась. Обновите карточку и повторите действие.")

    def payout_notice_channel(self, guild_id):
        row = self.db.execute(
            "SELECT channel_id FROM payout_notice_channels WHERE guild_id=?", (guild_id,),
        ).fetchone()
        return row["channel_id"] if row else None

    def set_payout_notice_channel(self, guild_id, actor_id, channel_id, *, expected=...):
        with self.transaction():
            if expected is not ... and self.payout_notice_channel(guild_id) != expected:
                raise UserError('Канал уведомлений изменился. Обновите раздел.')
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""
                INSERT INTO payout_notice_channels (guild_id, channel_id) VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id
            """, (guild_id, channel_id))
            self.audit(guild_id, actor_id, "payout.notice_channel_changed", {"channel_id": channel_id})
        return channel_id

    def payout_notices(self, guild_id, number):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM payout_notices WHERE guild_id=? AND sheet_id=?", (guild_id, number),
        )]

    def get_payout_notice(self, guild_id, number, user_id):
        row = self.db.execute("""
            SELECT * FROM payout_notices WHERE guild_id=? AND sheet_id=? AND user_id=?
        """, (guild_id, number, user_id)).fetchone()
        return dict(row) if row else None

    def claim_payout_notice(self, guild_id, number, user_id, channel_id, search_after):
        with self.transaction():
            sheet = self.payout_sheet(guild_id, number)
            if not sheet["ranked"] or sheet["state"] not in ("approved", "paid"):
                raise UserError("Уведомление можно отправить из утверждённой ведомости по рангам.")
            if not any(row["user_id"] == user_id and not row["excluded"] and row["amount"] > 0
                       for row in sheet["rows"]):
                raise UserError("У этого игрока нет суммы к выдаче в ведомости.")
            existing = self.get_payout_notice(guild_id, number, user_id)
            if existing:
                return existing
            if channel_id is None or channel_id != self.payout_notice_channel(guild_id):
                raise UserError("Настройте актуальный канал «Выплаты премии» и повторите отправку.")
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""
                INSERT INTO payout_notices (guild_id, sheet_id, user_id, channel_id, search_after)
                VALUES (?, ?, ?, ?, ?)
            """, (guild_id, number, user_id, channel_id, search_after))
            return self.get_payout_notice(guild_id, number, user_id)

    def bind_payout_notice(self, guild_id, number, user_id, channel_id, message_id):
        with self.transaction():
            notice = self.get_payout_notice(guild_id, number, user_id)
            if (notice is None or notice["channel_id"] != channel_id
                    or notice["message_id"] not in (None, message_id)):
                raise UserError("Сообщение не соответствует уведомлению о премии.")
            self.db.execute("""
                UPDATE payout_notices SET message_id=? WHERE guild_id=? AND sheet_id=? AND user_id=?
            """, (message_id, guild_id, number, user_id))
            return self.get_payout_notice(guild_id, number, user_id)

    def acknowledge_payout_notice(self, guild_id, number, user_id, channel_id, message_id):
        with self.transaction():
            notice = self.get_payout_notice(guild_id, number, user_id)
            if (notice is None or notice["channel_id"] != channel_id or message_id is None
                    or notice["message_id"] != message_id):
                raise UserError("Подтвердить ознакомление может только получатель этого уведомления.")
            if notice["acknowledged_at"] is not None:
                return notice
            self.db.execute("""
                UPDATE payout_notices SET acknowledged_at=? WHERE guild_id=? AND sheet_id=? AND user_id=?
            """, (timestamp(), guild_id, number, user_id))
            self.db.execute("""
                UPDATE payout_sheets SET post_revision=post_revision+1 WHERE guild_id=? AND id=?
            """, (guild_id, number))
            self.audit(guild_id, user_id, "payout.acknowledged", {"id": number, "message_id": message_id})
            return self.get_payout_notice(guild_id, number, user_id)
