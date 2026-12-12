"""Публикации скупщика, подписки и создание заданий на рассылку."""

from uuid import uuid4

from lafamily.errors import UserError


class PriceStore:
    def price_settings(self, guild_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM price_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return dict(row) if row else None

    def configure_prices(self, guild_id: str, actor_id: str, channel_id: str, *, expected=...):
        with self.transaction():
            if expected is not ... and self.price_settings(guild_id) != expected:
                raise UserError('Канал цен изменился. Обновите раздел.')
            self.ensure_channel_separation(guild_id, channel_id, 'prices')
            self.db.execute("""INSERT INTO price_settings VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id""", (guild_id, channel_id))
            self.audit(guild_id, actor_id, "prices.settings.updated", {"channel_id": channel_id})

    def latest_price_publication(self, guild_id: str, channel_id: str):
        rows = self.db.execute("SELECT * FROM price_publications WHERE guild_id=? AND channel_id=? AND state='published'", (guild_id, channel_id)).fetchall()
        return dict(max(rows, key=lambda row: int(row['source_id']))) if rows else None

    def price_publication(self, guild_id: str, source_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM price_publications WHERE guild_id=? AND source_id=?", (guild_id, source_id)).fetchone()
        return dict(row) if row else None

    def price_message_ids(self, guild_id, channel_id):
        return {value for row in self.db.execute('SELECT source_id,result_id FROM price_publications WHERE guild_id=? AND channel_id=?',
                (guild_id,channel_id)) for value in row if value is not None}

    def claim_price_publication(self, guild_id: str, channel_id: str, source_id: str, fingerprint: str) -> bool:
        # Запись до отправки защищает от повторной публикации после перезапуска или неоднозначного сбоя.
        result = self.db.execute("INSERT OR IGNORE INTO price_publications "
                                 "(source_id,guild_id,channel_id,result_id,fingerprint,state,notifications_complete) "
                                 "VALUES (?, ?, ?, NULL, ?, 'pending', 0)",
                                 (source_id, guild_id, channel_id, fingerprint))
        return bool(result.rowcount)

    def save_price_publication(self, guild_id: str, source_id: str, result_id: str, fingerprint: str):
        self.db.execute("""UPDATE price_publications SET result_id=?, fingerprint=?, state='published', notifications_complete=0
            WHERE guild_id=? AND source_id=?""", (result_id, fingerprint, guild_id, source_id))

    def uncertain_price_publication(self, guild_id: str, source_id: str):
        self.db.execute("UPDATE price_publications SET state='uncertain' WHERE guild_id=? AND source_id=?", (guild_id, source_id))

    def release_failed_price_publication(self, guild_id, source_id):
        # Только подтверждённый отказ Discord позволяет безопасно повторить отправку.
        self.db.execute("DELETE FROM price_publications WHERE guild_id=? AND source_id=? AND state='pending'", (guild_id,source_id))

    def price_subscriptions(self, guild_id: str, user_id: str):
        return [row['item'] for row in self.db.execute(
            "SELECT item FROM price_subscriptions WHERE guild_id=? AND user_id=? ORDER BY item",
            (guild_id, user_id))]

    def price_subscription_modes(self, guild_id, user_id):
        return {r['item']: r['threshold'] for r in self.db.execute(
            'SELECT item, threshold FROM price_subscriptions WHERE guild_id=? AND user_id=?', (guild_id, user_id))}

    def replace_price_subscriptions(self, guild_id: str, user_id: str, items: list[str], modes=None):
        # Сохраняем весь выбор одной транзакцией. Для оставленных товаров не сбрасываем защиту от дублей.
        selected = set(items)
        if modes is not None and (set(modes) != selected or any(v not in ('max', 'near') for v in modes.values())):
            raise UserError('Неверный режим уведомлений.')
        with self.transaction():
            previous = self.price_subscription_modes(guild_id, user_id)
            for old in previous:
                if old not in selected:
                    self.db.execute("DELETE FROM price_subscriptions WHERE guild_id=? AND user_id=? AND item=?",
                                    (guild_id, user_id, old))
            for item in selected:
                self.db.execute("INSERT OR IGNORE INTO price_subscriptions(guild_id, user_id, item, notified) VALUES (?, ?, ?, 0)",
                                (guild_id, user_id, item))
                if modes is not None:
                    # Смена порога начинает новый цикл только для изменённого товара.
                    self.db.execute("UPDATE price_subscriptions SET threshold=?, notified=0, notified_attempt_id=NULL WHERE guild_id=? AND user_id=? AND item=? AND threshold<>?",
                                    (modes[item], guild_id, user_id, item, modes[item]))
            if previous != self.price_subscription_modes(guild_id, user_id):
                self._renew_price_selection(guild_id, user_id)
        return self.price_subscriptions(guild_id, user_id)

    def _renew_price_selection(self, guild_id, user_id):
        self.db.execute('UPDATE price_subscriptions SET selection_id=? WHERE guild_id=? AND user_id=?',
                        (uuid4().hex, guild_id, user_id))

    def set_price_subscription(self, guild_id: str, user_id: str, item: str, enabled: bool):
        # Повторное включение сохраняет флаг уведомления, чтобы не получить лишний тег.
        with self.transaction():
            if enabled:
                changed = self.db.execute("INSERT OR IGNORE INTO price_subscriptions(guild_id,user_id,item,notified) VALUES (?,?,?,0)",
                                          (guild_id, user_id, item))
            else:
                changed = self.db.execute("DELETE FROM price_subscriptions WHERE guild_id=? AND user_id=? AND item=?",
                                          (guild_id, user_id, item))
            if changed.rowcount:
                self._renew_price_selection(guild_id, user_id)
        return self.price_subscriptions(guild_id, user_id)

    def claim_price_alerts(self, guild_id: str, source_id: str, maximum_items: list[str], near_items=None,
                           *, include_existing_matches=False, queue_payload=None):
        # Флаг сохраняется ДО отправки: неоднозначный сетевой сбой не вызывает повторных тегов.
        # Старые отчёты не сбрасывают флаги текущих цен при ручной обработке.
        with self.transaction():
            cursor = self.db.execute("SELECT source_id FROM price_alert_cursor WHERE guild_id=?", (guild_id,)).fetchone()
            if cursor and int(source_id) < int(cursor['source_id']):
                return []
            if not cursor:
                previous = self.db.execute("SELECT source_id FROM price_publications WHERE guild_id=?", (guild_id,)).fetchall()
                if any(int(row['source_id']) > int(source_id) for row in previous):
                    return []
            self.db.execute("INSERT INTO price_alert_cursor VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET source_id=excluded.source_id",
                            (guild_id, source_id))
            if queue_payload is not None:
                self._expire_queued_price_jobs(guild_id, source_id, queue_payload['revision'])
            subscriptions = self.db.execute("SELECT * FROM price_subscriptions WHERE guild_id=?", (guild_id,)).fetchall()
            alerts = []
            new_recipients = set()
            new_signals = set()
            for row in subscriptions:
                matches_threshold = row['item'] in ((near_items or []) if row['threshold'] == 'near' else maximum_items)
                if matches_threshold and (include_existing_matches or not row['notified']):
                    alerts.append({'user_id': row['user_id'], 'item': row['item'], 'threshold': row['threshold'],
                                   'selection_id': row['selection_id']})
                    if not row['notified']:
                        new_recipients.add(row['user_id'])
                        new_signals.add((row['user_id'], row['item']))
                self.db.execute("UPDATE price_subscriptions SET notified=? WHERE guild_id=? AND user_id=? AND item=?",
                                (int(matches_threshold), guild_id, row['user_id'], row['item']))
                if not matches_threshold:
                    self.db.execute("UPDATE price_subscriptions SET notified_attempt_id=NULL WHERE guild_id=? AND user_id=? AND item=?",
                                    (guild_id, row['user_id'], row['item']))
            # Уже подходящие товары дополняют ЛС получателя только при новом сигнале.
            alerts = [alert for alert in alerts if alert['user_id'] in new_recipients]
            alerts = self.track_price_alerts(guild_id, source_id, alerts)
            for alert in alerts:
                if (alert['user_id'], alert['item']) in new_signals:
                    self.db.execute("UPDATE price_subscriptions SET notified_attempt_id=? WHERE guild_id=? AND user_id=? AND item=?",
                                    (alert['attempt_id'], guild_id, alert['user_id'], alert['item']))
            if queue_payload is not None:
                self._queue_claimed_price_alerts(guild_id, source_id, alerts, **queue_payload)
                self.finish_price_notifications(guild_id, source_id)
            return alerts
