"""Шаблоны, расписания и попытки доставки анонсов."""

from lafamily.errors import UserError


class AnnouncementStore:
    def announcement_storage(self, guild_id):
        row = self.db.execute('SELECT * FROM announcement_settings WHERE guild_id=?', (guild_id,)).fetchone()
        return dict(row) if row else None

    def configure_announcement_storage(self, guild_id, channel_id):
        with self.transaction():
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute('INSERT INTO announcement_settings VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id', (guild_id,channel_id))

    def announcement_template(self, guild_id, number):
        row = self.db.execute('SELECT * FROM announcement_templates WHERE guild_id=? AND id=?', (guild_id,number)).fetchone()
        return dict(row) if row else None

    def announcement_templates(self, guild_id):
        return [dict(r) for r in self.db.execute('SELECT * FROM announcement_templates WHERE guild_id=? ORDER BY name', (guild_id,))]

    def save_announcement_template(self, guild_id, name, channel_id, role_id, body, image_ref=None, clear_image=False):
        with self.transaction():
            self.ensure_channel_separation(guild_id, channel_id)
            self.db.execute("""INSERT INTO announcement_templates(guild_id,name,channel_id,role_id,body,image_ref)
                VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id,name) DO UPDATE SET
                channel_id=excluded.channel_id, role_id=excluded.role_id, body=excluded.body,
                image_ref=CASE WHEN ? THEN NULL WHEN excluded.image_ref IS NOT NULL THEN excluded.image_ref ELSE announcement_templates.image_ref END""",
                (guild_id,name,channel_id,role_id,body,image_ref,int(clear_image)))
            return self.db.execute('SELECT id FROM announcement_templates WHERE guild_id=? AND name=?',(guild_id,name)).fetchone()['id']

    def create_announcement_schedule(self, guild_id, template_id, kind, starts_at, days, clock):
        with self.transaction():
            if not self.announcement_template(guild_id,template_id):
                raise UserError('Шаблон не найден на этом сервере.')
            result = self.db.execute('INSERT INTO announcement_schedules(guild_id,template_id,kind,starts_at,days,clock) VALUES (?,?,?,?,?,?)',
                                     (guild_id,template_id,kind,starts_at,days,clock))
            return result.lastrowid

    def announcement_schedules(self, guild_id, enabled_only=False):
        return [dict(r) for r in self.db.execute("""SELECT s.*,t.name,t.channel_id,t.role_id,t.body,t.image_ref
            FROM announcement_schedules s JOIN announcement_templates t ON t.id=s.template_id
            WHERE s.guild_id=? AND (?=0 OR s.enabled=1) ORDER BY s.id""",(guild_id,int(enabled_only)))]

    def disable_announcement_schedule(self, guild_id, number):
        result = self.db.execute('UPDATE announcement_schedules SET enabled=0 WHERE guild_id=? AND id=?',(guild_id,number))
        if not result.rowcount:
            raise UserError('Расписание на этом сервере не найдено.')

    def announcement_attempt(self, schedule_id, starts_at):
        row = self.db.execute('SELECT * FROM announcement_attempts WHERE schedule_id=? AND starts_at=?',(schedule_id,starts_at)).fetchone()
        return dict(row) if row else None

    def claim_announcement(self, schedule_id, starts_at):
        with self.transaction():
            result = self.db.execute("""INSERT OR IGNORE INTO announcement_attempts(schedule_id,starts_at,state)
                SELECT id,?,'pending' FROM announcement_schedules WHERE id=? AND enabled=1""",(starts_at,schedule_id))
            return bool(result.rowcount)

    def finish_announcement(self, schedule_id, starts_at, state, message_id):
        self.db.execute('UPDATE announcement_attempts SET state=?,message_id=? WHERE schedule_id=? AND starts_at=?',
                        (state,message_id,schedule_id,starts_at))

    def recurring_notice(self, guild_id, number):
        row = self.db.execute('SELECT * FROM recurring_notices WHERE guild_id=? AND id=?',
                              (guild_id, number)).fetchone()
        if row is None:
            raise UserError('Оповещение на этом сервере не найдено.')
        return dict(row)

    def recurring_notices(self, guild_id, enabled_only=False):
        return [dict(row) for row in self.db.execute('''SELECT * FROM recurring_notices
            WHERE guild_id=? AND (?=0 OR enabled=1) ORDER BY id''', (guild_id, int(enabled_only)))]

    def save_recurring_notice(self, guild_id, request_id, draft):
        with self.transaction():
            self.ensure_channel_separation(guild_id, draft['channel_id'])
            values = (draft['role_id'], draft['clock'], draft['days'], draft['body'], int(draft['enabled']))
            if draft.get('id') is None:
                self.db.execute('''INSERT INTO recurring_notices
                    (guild_id,request_id,channel_id,role_id,clock,days,body,enabled,name) VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(request_id) DO NOTHING''',
                    (guild_id, request_id, draft['channel_id'], *values, draft.get('name')))
                return self.db.execute('SELECT id FROM recurring_notices WHERE guild_id=? AND request_id=?',
                                       (guild_id, request_id)).fetchone()['id']
            result = self.db.execute('''UPDATE recurring_notices SET role_id=?,clock=?,days=?,body=?,enabled=?,
                revision=revision+1 WHERE guild_id=? AND id=? AND revision=?''',
                (*values, guild_id, draft['id'], draft['revision']))
            if not result.rowcount:
                raise UserError('Оповещение уже изменилось. Откройте его заново.')
            return draft['id']

    def claim_recurring_notice(self, guild_id, number, revision, day):
        # Захват дня до сетевой отправки защищает от дублей после перезапуска.
        result = self.db.execute('''UPDATE recurring_notices SET last_day=? WHERE guild_id=? AND id=?
            AND revision=? AND enabled=1 AND (last_day IS NULL OR last_day<?)''',
            (day, guild_id, number, revision, day))
        return bool(result.rowcount)
