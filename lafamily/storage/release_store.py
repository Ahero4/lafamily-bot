"""Каналы и состояние публикации обновлений бота."""


class ReleaseStore:
    def release_channel(self, guild_id):
        row = self.db.execute('SELECT * FROM release_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return dict(row) if row else None

    def configure_release_channel(self, guild_id, actor_id, channel_id):
        with self.transaction():
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute('INSERT INTO release_settings VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id', (guild_id, channel_id))
            self.audit(guild_id, actor_id, 'release.channel.updated', {'channel_id': channel_id})

    def release_publication(self, guild_id, version):
        row = self.db.execute('SELECT * FROM release_publications WHERE guild_id=? AND version=?', (guild_id, version)).fetchone()
        return dict(row) if row else None

    def claim_release(self, guild_id, version):
        with self.transaction():
            result = self.db.execute("INSERT OR IGNORE INTO release_publications(guild_id,version,state) VALUES (?,?,'pending')", (guild_id, version))
            return bool(result.rowcount)

    def save_release(self, guild_id, version, message_id):
        self.db.execute("UPDATE release_publications SET state='published', message_id=? WHERE guild_id=? AND version=?", (message_id, guild_id, version))

    def uncertain_release(self, guild_id, version):
        self.db.execute("UPDATE release_publications SET state='uncertain' WHERE guild_id=? AND version=?", (guild_id, version))

    def claim_release_delivery(self, guild_id, channel_id, version):
        with self.transaction():
            # Ранее опубликованный, но теперь отсутствующий в истории пост можно восстановить.
            result = self.db.execute("""INSERT INTO release_deliveries(guild_id,channel_id,version,state)
                VALUES (?,?,?,'pending') ON CONFLICT(guild_id,channel_id,version)
                DO UPDATE SET state='pending', message_id=NULL WHERE release_deliveries.state='published'""",
                (guild_id, channel_id, version))
            return bool(result.rowcount)

    def save_release_delivery(self, guild_id, channel_id, version, message_id):
        self.db.execute("""INSERT INTO release_deliveries VALUES (?,?,?,'published',?)
            ON CONFLICT(guild_id,channel_id,version) DO UPDATE SET state='published', message_id=excluded.message_id""",
            (guild_id, channel_id, version, message_id))

    def release_failed_release_delivery(self, guild_id, channel_id, version):
        """Освободить только неотправленную публикацию после явного отказа Discord."""
        result = self.db.execute("DELETE FROM release_deliveries WHERE guild_id=? AND channel_id=? "
                                 "AND version=? AND state='pending' AND message_id IS NULL",
                                 (guild_id, channel_id, version))
        return bool(result.rowcount)

    def uncertain_release_delivery(self, guild_id, channel_id, version):
        self.db.execute("UPDATE release_deliveries SET state='uncertain' WHERE guild_id=? AND channel_id=? AND version=?",
                        (guild_id, channel_id, version))
