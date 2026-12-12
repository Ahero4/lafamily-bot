"""Подписки на реакции и выдача роли."""

from lafamily.errors import UserError


class ReactionStore:
    def reaction_subscription(self, guild_id, player_id):
        row = self.db.execute('SELECT emoji FROM reaction_subscriptions WHERE guild_id=? AND player_id=?',
                              (guild_id, player_id)).fetchone()
        return row['emoji'] if row else None

    def list_reaction_subscriptions(self, guild_id, page, page_size):
        count = self.db.execute('SELECT COUNT(*) FROM reaction_subscriptions WHERE guild_id=?', (guild_id,)).fetchone()[0]
        rows = self.db.execute('''SELECT player_id, emoji FROM reaction_subscriptions WHERE guild_id=?
                                ORDER BY player_id LIMIT ? OFFSET ?''', (guild_id, page_size, (page - 1) * page_size))
        return [tuple(row) for row in rows], max(1, (count + page_size - 1) // page_size)

    def save_reaction_subscription(self, guild_id, player_id, emoji, *, existing_only=False):
        if existing_only:
            updated = self.db.execute('UPDATE reaction_subscriptions SET emoji=? WHERE guild_id=? AND player_id=?',
                                      (emoji, guild_id, player_id))
            if updated.rowcount == 0:
                raise UserError('Подписка с таким ID не найдена.')
        else:
            self.db.execute('''INSERT INTO reaction_subscriptions(guild_id,player_id,emoji) VALUES (?,?,?)
                               ON CONFLICT(guild_id,player_id) DO UPDATE SET emoji=excluded.emoji''',
                            (guild_id, player_id, emoji))

    def delete_reaction_subscription(self, guild_id, player_id):
        return bool(self.db.execute('DELETE FROM reaction_subscriptions WHERE guild_id=? AND player_id=?',
                                    (guild_id, player_id)).rowcount)

    def reaction_role_settings(self, guild_id):
        row = self.db.execute('SELECT * FROM reaction_role_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return dict(row) if row else None

    def configure_reaction_role(self, guild_id, actor_id, channel_id, message_id, role_id, grant_emoji):
        with self.transaction():
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute('''INSERT INTO reaction_role_settings VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id)
                DO UPDATE SET channel_id=excluded.channel_id,message_id=excluded.message_id,role_id=excluded.role_id,
                    grant_emoji=excluded.grant_emoji,revoke_emoji=excluded.revoke_emoji''',
                (guild_id, channel_id, message_id, role_id, grant_emoji, ''))
            self.audit(guild_id, actor_id, 'reaction_role.configured',
                       {'channel_id': channel_id, 'message_id': message_id, 'role_id': role_id})

    def finish_reaction_role_upgrade(self, guild_id, message_id):
        self.db.execute("UPDATE reaction_role_settings SET revoke_emoji='' WHERE guild_id=? AND message_id=?",
                        (guild_id, message_id))
