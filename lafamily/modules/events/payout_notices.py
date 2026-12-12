"""Уведомления о ручной выдаче и подтверждение ознакомления."""

import asyncio
import hashlib
from weakref import WeakValueDictionary

import discord
from aiohttp import ClientError

from lafamily.storage.async_database import database_call
from lafamily.errors import UserError
from lafamily.permissions import require_access_async
from lafamily.responses import send_error


_notice_locks = WeakValueDictionary()
_DISCORD_ERRORS = (discord.HTTPException, discord.RateLimited, ClientError, OSError)


def _notice_lock(guild_id, number, user_id):
    return _notice_locks.setdefault((guild_id, number, user_id), asyncio.Lock())


def _check_server(interaction):
    if interaction.guild is None or interaction.guild_id != interaction.client.config.guild_id:
        raise UserError('Действие доступно только на сервере семьи.')
    if getattr(interaction.client, 'backups', None) and interaction.client.backups.restoring:
        raise UserError('База восстанавливается. Повторите действие после запуска бота.')


async def payout_notice_destination(interaction, channel_id):
    try:
        channel = await interaction.guild.fetch_channel(int(channel_id))
    except discord.NotFound as error:
        raise UserError('Канал выплат не найден. Проверьте его ID.') from error
    except _DISCORD_ERRORS as error:
        raise UserError('Канал выплат недоступен. Проверьте права бота и попробуйте снова.') from error
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
        raise UserError('Укажите текстовый канал сервера семьи.')
    bot_member = channel.guild.me
    permissions = channel.permissions_for(bot_member) if bot_member else None
    if not (permissions and permissions.view_channel and permissions.send_messages
            and permissions.embed_links and permissions.read_message_history):
        raise UserError('Боту нужны просмотр канала выплат, отправка сообщений, вставка ссылок и чтение истории.')
    return channel


def _footer(number, token):
    return f'LaFamily · выплата #{number} · {token}'


def _owns_notice(message, bot_id, number, token):
    return (message.author.id == bot_id and len(message.embeds) == 1
            and message.embeds[0].footer.text == _footer(number, token))


def _notice_embed(number, token, amount):
    return discord.Embed(
        title=f'Выплата премии · ведомость #{number}',
        description=f'Выдана премия **${amount:,}**. Нажмите «Подтвердить», чтобы отметить ознакомление.',
        colour=0x43B581,
    ).set_footer(text=_footer(number, token))


def _notice_view(number, user_id, token):
    view = discord.ui.View(timeout=None)
    view.add_item(PayoutNoticeButton(number, user_id, token))
    return view


async def _available_recipient(channel, user_id):
    member = channel.guild.get_member(int(user_id))
    if member is None:
        try:
            member = await channel.guild.fetch_member(int(user_id))
        except discord.NotFound as error:
            raise UserError('Игрок больше не состоит на сервере семьи.') from error
    if not channel.permissions_for(member).view_channel:
        raise UserError('У игрока нет доступа к каналу «Выплаты премии».')
    return member


async def _last_message_id(channel):
    latest = await anext(channel.history(limit=1), None)
    return str(latest.id) if latest else '0'


async def send_ranked_notice(interaction, store, number, user_id):
    _check_server(interaction)
    await require_access_async(interaction, store, 'admin')
    guild_id = str(interaction.guild_id)
    user_id = str(user_id)
    async with _notice_lock(guild_id, number, user_id):
        receipt = await database_call(store, 'get_payout_notice', guild_id, number, user_id)
        if receipt and receipt['acknowledged_at']:
            return receipt
        channel_id = receipt['channel_id'] if receipt else await database_call(store, 'payout_notice_channel', guild_id)
        if not channel_id:
            raise UserError('Сначала укажите канал командой /баллы ведомости канал.')
        channel = await payout_notice_destination(interaction, channel_id)
        try:
            member = None
            if receipt is None:
                member = await _available_recipient(channel, user_id)
                boundary = await _last_message_id(channel)
                receipt = await database_call(store, 'claim_payout_notice', guild_id, number, user_id,
                                              channel_id, boundary)
                if receipt['channel_id'] != channel_id:
                    raise UserError('Канал выплаты изменился. Повторите выбор игрока.')
            return await _deliver_notice(interaction, store, channel, receipt, member)
        except _DISCORD_ERRORS as error:
            raise UserError('Discord не подтвердил отправку или обновление уведомления. '
                            'Выберите игрока снова, чтобы проверить сообщение и завершить отправку.') from error


async def _deliver_notice(interaction, store, channel, receipt, member):
    guild_id, number, user_id = receipt['guild_id'], receipt['sheet_id'], receipt['user_id']
    bot_id = interaction.client.user.id
    sheet = await database_call(store, 'payout_sheet', guild_id, number)
    amount = next(row['amount'] for row in sheet['rows'] if row['user_id'] == user_id)
    identity = (guild_id, sheet['request_id'], sheet['approved_at'], number, user_id, amount)
    token = hashlib.sha256(f'payout-notice:{identity}'.encode()).hexdigest()[:24]
    message = None
    if receipt['message_id']:
        try:
            message = await channel.fetch_message(int(receipt['message_id']))
        except discord.NotFound as error:
            raise UserError('Сохранённое уведомление удалено из канала выплат.') from error
    else:
        boundary = discord.Object(id=int(receipt['search_after']))
        async for candidate in channel.history(limit=None, after=boundary):
            if _owns_notice(candidate, bot_id, number, token):
                message = candidate
                break
    if message is None:
        current = await database_call(store, 'payout_notice_channel', guild_id)
        if current is None:
            raise UserError('Сначала укажите канал командой /баллы ведомости канал.')
        if current != receipt['channel_id']:
            channel = await payout_notice_destination(interaction, current)
            member = await _available_recipient(channel, user_id)
            boundary = await _last_message_id(channel)
            receipt = await database_call(store, 'move_pending_payout_notice', guild_id, number, user_id,
                                          receipt['channel_id'], current, boundary)
        elif member is None:
            member = await _available_recipient(channel, user_id)
        if await database_call(store, 'payout_notice_channel', guild_id) != receipt['channel_id']:
            raise UserError('Канал выплаты изменился. Повторите выбор игрока.')
        nonce = hashlib.sha256(f'{token}:{channel.id}'.encode()).hexdigest()[:24]
        message = await channel.send(
            f'<@{user_id}>', embed=_notice_embed(number, token, amount), nonce=nonce,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member], replied_user=False),
        )
    if message.channel.id != channel.id or not _owns_notice(message, bot_id, number, token):
        raise UserError('Discord вернул другое сообщение. Проверьте канал выплат.')
    if not receipt['message_id']:
        receipt = await database_call(store, 'bind_payout_notice', guild_id, number, user_id,
                                      str(channel.id), str(message.id))
    # Кнопка появляется после привязки к БД, поэтому первое нажатие уже можно принять.
    if not receipt['acknowledged_at'] and not message.components:
        await message.edit(view=_notice_view(number, user_id, token), allowed_mentions=discord.AllowedMentions.none())
    return receipt


class PayoutNoticeButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r'lafpayout:ack:(?P<number>[0-9]{1,19}):(?P<user>[0-9]{1,20}):(?P<token>[0-9a-f]{24})'):
    def __init__(self, number, user_id, token):
        super().__init__(discord.ui.Button(label='Подтвердить', style=discord.ButtonStyle.success,
                                           custom_id=f'lafpayout:ack:{number}:{user_id}:{token}'))
        self.number = number
        self.user_id = user_id
        self.token = token

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['number']), match['user'], match['token'])

    async def callback(self, interaction):
        try:
            _check_server(interaction)
            if str(interaction.user.id) != self.user_id:
                raise UserError('Подтвердить ознакомление может только получатель премии.')
            message = interaction.message
            if message is None or not _owns_notice(message, interaction.client.user.id, self.number, self.token):
                raise UserError('Уведомление о выплате не найдено.')
            await interaction.response.defer(ephemeral=True, thinking=True)
            guild_id = str(interaction.guild_id)
            async with _notice_lock(guild_id, self.number, self.user_id):
                await database_call(interaction.client.store, 'acknowledge_payout_notice', guild_id,
                                    self.number, self.user_id, str(interaction.channel_id), str(message.id))
                text = 'Ознакомление с выплатой подтверждено.'
                try:
                    embed = message.embeds[0].copy()
                    embed.description = embed.description.split('\n', 1)[0].split(' Нажмите ', 1)[0]
                    embed.description += '\n✅ Ознакомление подтверждено.'
                    await message.edit(embed=embed, view=None, allowed_mentions=discord.AllowedMentions.none())
                except _DISCORD_ERRORS:
                    text += ' Discord пока не обновил карточку.'
            await interaction.edit_original_response(content=text)
        except Exception as error:
            await send_error(interaction, error)
