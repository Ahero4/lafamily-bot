"""Сохраняемая очередь компактных ЛС. Отправленные задачи не повторяются."""
import asyncio
import re
from datetime import datetime
from types import SimpleNamespace
import discord
from discord.ext import tasks
from lafamily.storage.async_database import database_call
from lafamily.delivery_failure import delivery_failure, unreachable_recipient
from lafamily.diagnostics import log_error
from lafamily.modules.events.time import MOSCOW
from .parser import LIMITS, price_dm_revision
from .notifications import price_alert_prefix
from .delivery_reports import send_admin_delivery_report


BUYER_NUMBERS = re.compile(r' · (№[123](?:, №[123])*) · ')
LEGACY_ESTIMATE = re.compile(r' \(≈\$\d+ \(расчёт\)\)')


async def enqueue_notifications(store,message,report):
    revision=price_dm_revision(report)
    maxima,near,prices={},{},{}
    for item,limit in LIMITS.items():
        rows=[(buyer,values[item]) for buyer,values in report.buyers.items()] if limit['bonus'] is not None else [('продукты',report.products[item])]
        best=max(row.base for _,row in rows)
        places=', '.join(f'№{buyer}' if buyer!='продукты' else buyer for buyer,row in rows if row.base==best)
        prices[item]=(best,places)
        if best>=limit['base']:maxima[item]=True
        if limit['base']*95<=best*100<=limit['base']*100:near[item]=True
    lines = {}
    for item, (price, places) in prices.items():
        buyer = places if places == 'продукты' else f'**Скупщик** **{places}**'
        prefix = f'{price_alert_prefix(report, item, price)} | {buyer} · '
        lines[item] = {
            mode: prefix + label
            for mode, label in (('near', '95–100%'), ('max', 'максимум'))
        }
    await database_call(
        store, 'claim_price_alerts', str(message.guild.id), str(message.id), list(maxima), list(near),
        include_existing_matches=True,
        queue_payload={'revision': revision, 'channel_id': str(message.channel.id), 'lines': lines},
    )


class PriceQueue:
    def __init__(self,client,store,guild_id):
        self.client,self.store,self.guild_id=client,store,guild_id
        self.lock=asyncio.Lock();self.recovered=False
        self.next_cleanup = 0.0

    def start(self):
        if not self.poll.is_running():self.poll.start()

    async def close(self):
        task=self.poll.get_task();self.poll.cancel()
        if task:
            try:await task
            except asyncio.CancelledError:pass

    @tasks.loop(seconds=5)
    async def poll(self):
        try:
            if not self.client.is_ready() or getattr(getattr(self.client, 'backups', None), 'restoring', False):
                return
            now = asyncio.get_running_loop().time()
            if now >= self.next_cleanup:
                self.next_cleanup = now + 600
                try:
                    await database_call(self.store, 'prune_price_history', str(self.guild_id))
                except Exception as error:
                    log_error('Не удалось очистить историю скупщика', error)
                else:
                    self.next_cleanup = now + 86400
            await self.drain()
        except Exception as error:log_error('Ошибка очереди ЛС скупщика',error)

    async def drain(self):
        async with self.lock:
            if not self.recovered:
                await database_call(self.store,'recover_price_jobs',str(self.guild_id));self.recovered=True
            for _ in range(20):
                if getattr(getattr(self.client,'backups',None),'restoring',False):return
                job=await database_call(self.store,'claim_price_job',str(self.guild_id))
                if not job:break
                await self.deliver(job)
            for run in await database_call(self.store,'queued_admin_reports',str(self.guild_id)):
                try:
                    channel=await self.client.fetch_channel(int(run['channel_id']))
                    await send_admin_delivery_report(self.store,SimpleNamespace(id=int(run['source_id']),guild=channel.guild,channel=channel),run['id'])
                except Exception as error:log_error('Не завершён отчёт очереди ЛС',error)

    async def deliver(self,job):
        if not await database_call(self.store, 'prepare_price_job', job):
            return
        sending = False
        message = None
        state,error_type,failure='sent',None,None
        stage = 'Получение канала цен'
        try:
            channel=await self.client.fetch_channel(int(job['channel_id']))
            if str(channel.guild.id)!=job['guild_id']:raise ValueError('GuildMismatch')
            stage = 'Проверка получателя'
            member=await channel.guild.fetch_member(int(job['user_id']))
            stage = 'Проверка доступа к каналу цен'
            if not channel.permissions_for(member).view_channel:
                state,error_type='forbidden','ChannelAccessDenied'
            else:
                stage = 'Подготовка сообщения'
                body = await database_call(self.store, 'price_job_body', job)
                if not body:
                    await database_call(self.store, 'finish_price_job', job['id'], 'failed', 'SubscriptionChanged')
                    return
                # Убираем расчёт и из задач, сохранённых предыдущей версией.
                body = LEGACY_ESTIMATE.sub('', body)
                formatted_body = BUYER_NUMBERS.sub(r' · **Скупщик** **\1** · ', body)
                sent_at = datetime.now(MOSCOW).strftime('**%H:%M** %d.%m.%Y МСК')
                footer = (
                    f"\nОтправлено: {sent_at}.\n"
                    f'https://discord.com/channels/{job["guild_id"]}/{job["channel_id"]}/{job["source_id"]}'
                )
                content = formatted_body + footer
                if len(content) > 2000:
                    # Старые задачи разбивались до добавления жирных подписей.
                    content = body + footer
                stage = 'Отправка ЛС'
                sending=True
                await member.send(content=content, allowed_mentions=discord.AllowedMentions.none())
            message=SimpleNamespace(id=int(job['source_id']),guild=channel.guild,channel=channel)
        except Exception as error:
            error_type=type(error).__name__
            failure = delivery_failure(error, stage)
            if isinstance(error,discord.Forbidden):state='forbidden'
            elif isinstance(error,discord.NotFound):state='not_found'
            elif not sending and job['tries']<2 and not isinstance(error,discord.HTTPException):
                log_error(f'Подготовка ЛС будет повторена. {failure}', error)
                await database_call(self.store,'defer_price_job',job['id'],error_type);return
            elif sending and (not isinstance(error,discord.HTTPException) or error.status>=500):state='uncertain'
            else:state='failed'
            log_error('Ошибка доставки ЛС из очереди',error)
            if unreachable_recipient(error, stage):
                await database_call(self.store, 'finish_unreachable_price_recipient', job['guild_id'], job['user_id'],
                                    job['attempt_ids'], state, error_type, failure, job_id=job['id'])
                return
        await database_call(self.store,'finish_price_job',job['id'],state,error_type,failure)
        if message:
            run=await database_call(self.store,'price_job_run',job['id'])
            summary=await database_call(self.store,'price_delivery_summary',job['guild_id'],run)
            if summary and not summary['pending'] and summary['admin_state']=='pending':
                await send_admin_delivery_report(self.store,message,run)
