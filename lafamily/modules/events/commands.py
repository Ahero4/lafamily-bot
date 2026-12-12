"""Группы МП, баллов, справки и общих функций бота."""

from io import BytesIO
import asyncio
import re
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.utils import escape_markdown

from lafamily.storage.database import Store
from lafamily.errors import UserError
from lafamily.modules.admin_start import admin_setup_guide
from lafamily.release import VERSION, LATEST_UPDATE
from lafamily.storage.async_database import database_call
from lafamily.info import send_info, send_farm_info, send_payout_info, send_admin_info, send_command_list, send_help_menu
from lafamily.command_groups import command_group
from lafamily.modules.events.models import Draft, new_direct_report_request_id, parse_event_type_id
from lafamily.modules.events.payout_calculation import MAX_RANK_THRESHOLD
from lafamily.modules.events.ranked_payouts import open_ranked_payout
from lafamily.modules.events.ranking import RANKING_PAGE_SIZE, RankingView
from lafamily.modules.events.service import EventService
from lafamily.modules.events.time import MOSCOW, display_date, parse_event_date, week_range
from lafamily.modules.events.ui import report_embed
from lafamily.permissions import require_access_async
from lafamily.settings_ui import SettingsView
from lafamily.confirmations import ConfirmAction

WEEKS = [app_commands.Choice(name="Текущая", value=0), app_commands.Choice(name="Прошлая", value=-1)]


@app_commands.guild_only()
class EventCommands(app_commands.Group):
    def __init__(self, service: EventService):
        super().__init__(name="мп", description="Мероприятия семьи")
        self.service = service
        kinds = app_commands.Group(name="виды", description="Виды мероприятий и ставки")
        for command in (self.list_types, self.add_type, self.disable_type):
            self.remove_command(command.name)
            kinds.add_command(command)
        self.add_command(kinds)

    async def type_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        # Автодополнение нельзя отложить через defer: при занятой базе отвечаем пустым списком.
        try:
            types = await asyncio.wait_for(database_call(self.service.store, "types", str(interaction.guild_id)), timeout=1)
        except TimeoutError:
            return []
        return [app_commands.Choice(name=f"{kind['name']} — {kind['points']} очк."[:100], value=str(kind["id"]))
                for kind in types if current.casefold() in kind["name"].casefold()][:25]

    @app_commands.command(name="создать", description="Создать отчёт о мероприятии", extras={"access": "organizer"})
    @app_commands.rename(kind="вид", date="дата", note="примечание", voice="голосовой-канал")
    @app_commands.describe(kind="Выберите вид МП из подсказок", date="Выберите «Сегодня» или введите ГГГГ-ММ-ДД ЧЧ:ММ по Москве", note="Краткое примечание", voice="Добавить находящихся в голосовом канале участников")
    async def create_report(self, interaction: discord.Interaction, kind: str, date: str | None = None, note: app_commands.Range[str, 1, 300] | None = None, voice: discord.VoiceChannel | None = None):
        # Фиксируем время до ожидания базы; повторное подтверждение его не меняет.
        created_at = datetime.now(UTC)
        await interaction.response.defer(thinking=True)
        await require_access_async(interaction, self.service.store, "organizer")
        guild_id = str(interaction.guild_id)
        await database_call(self.service.store, 'ensure_channel_separation', guild_id, str(interaction.channel_id))
        settings = await database_call(self.service.store, "settings", guild_id)
        if not settings:
            raise UserError("Сначала администратор должен выполнить /бот настройки.")
        event_type = await database_call(self.service.store, "event_type", guild_id, parse_event_type_id(kind))
        if not event_type:
            raise UserError("Выберите активный вид МП из подсказок.")
        draft = Draft(
            guild_id=guild_id, organizer_id=str(interaction.user.id), channel_id=settings["channel_id"],
            type_id=event_type["id"], type_name=event_type["name"], points=event_type["points"],
            occurred_at=parse_event_date(date, now=created_at), note=note or "",
            request_id=new_direct_report_request_id(),
            win_enabled=bool(event_type["win_enabled"]),
            available_win_bonus=event_type["win_bonus"], available_mvp_bonus=event_type["mvp_bonus"],
        )
        if voice is not None:
            if isinstance(voice, app_commands.AppCommandChannel):
                voice_id = voice.id
                try:
                    voice = interaction.guild.get_channel(voice_id) or await interaction.guild.fetch_channel(voice_id)
                except discord.DiscordException as error:
                    raise UserError("Выберите доступный голосовой канал этого сервера.") from error
            if not isinstance(voice, discord.VoiceChannel) or voice.guild.id != interaction.guild_id:
                raise UserError("Выберите голосовой канал этого сервера.")
            # Снимок присутствующих на момент создания; боты не получают баллы.
            if not voice.permissions_for(interaction.user).view_channel:
                raise UserError("У вас нет доступа к выбранному голосовому каналу.")
            draft.voice_channel_id = str(voice.id)
            draft.members = list(dict.fromkeys(str(member.id) for member in voice.members if not member.bot))
            if len(draft.members) > 100:
                raise UserError("В голосовом канале больше 100 участников. Выберите состав вручную.")
        await self.service.publish_draft(interaction, draft)

    @create_report.autocomplete("kind")
    async def report_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.type_choices(interaction, current)

    @create_report.autocomplete("date")
    async def date_autocomplete(self, interaction: discord.Interaction, current: str):
        today = datetime.now(MOSCOW).strftime("%d.%m.%Y")
        choices = [app_commands.Choice(name=f"Сегодня ({today}) — время при создании отчёта", value="сегодня")]
        # Автодополнение оставляет свободный ввод. Корректную ручную дату тоже можно выбрать.
        if current and current.strip().casefold() != "сегодня":
            try:
                parse_event_date(current)
            except UserError:
                pass
            else:
                choices.append(app_commands.Choice(name=f"Вручную: {current}", value=current))
        return choices

    @app_commands.command(name="список", description="Показать активные виды МП и очки")
    async def list_types(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        types = await database_call(self.service.store, "types", str(interaction.guild_id))
        content = "\n".join(f"{escape_markdown(kind['name'])} — {kind['points']} очк.; итог: {'вкл' if kind['win_enabled'] else 'выкл'}, победа +{kind['win_bonus']}, MVP +{kind['mvp_bonus']}" for kind in types)
        if len(content) <= 1800:
            await interaction.edit_original_response(content=content or "Виды МП ещё не настроены. Организаторы и руководство могут добавить их через /мп виды добавить.")
        else:
            raw = "\n".join(f"{kind['name']} — {kind['points']} очк." for kind in types)
            await interaction.edit_original_response(content="Список видов МП:", attachments=[discord.File(BytesIO(raw.encode("utf-8")), filename="event-types.txt")])

    @app_commands.command(name="добавить", description="Добавить вид МП или изменить его ставки", extras={"access": "organizer"})
    @app_commands.rename(name="название", points="очки", win="очки-победы", mvp="очки-mvp")
    @app_commands.describe(name="Выберите существующее название для изменения или введите новое",
                           points="Базовые очки; обязательны для нового вида, иначе сохраняются",
                           win="Бонус каждому за победу; 0 отключает итог, пропуск сохраняет ставку",
                           mvp="Дополнительные очки одному MVP; 0 отключает, пропуск сохраняет ставку")
    async def add_type(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 80],
                       points: app_commands.Range[int, 0, 1000000] | None = None,
                       win: app_commands.Range[int, 0, 1000000] | None = None,
                       mvp: app_commands.Range[int, 0, 1000000] | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, self.service.store, "organizer")
        kind = await database_call(self.service.store, "set_type", str(interaction.guild_id),
                                   str(interaction.user.id), name, points, win, mvp)
        await interaction.edit_original_response(content=(
            f"Вид МП «{escape_markdown(kind['name'])}» сохранён (ID {kind['id']}). "
            f"Базовые очки: {kind['points']}; победа: +{kind['win_bonus']}; MVP: +{kind['mvp_bonus']}. "
            "Ставки применяются к новым черновикам; открытые черновики и прошлые отчёты не меняются."))

    @add_type.autocomplete("name")
    async def type_name_autocomplete(self, interaction: discord.Interaction, current: str):
        # Возвращаем точное имя, чтобы редактирование не создавало новый вид.
        try:
            types = await asyncio.wait_for(database_call(self.service.store, "types", str(interaction.guild_id)), timeout=1)
        except TimeoutError:
            return []
        return [app_commands.Choice(name=kind["name"], value=kind["name"])
                for kind in types if current.casefold() in kind["name"].casefold()][:25]

    @app_commands.command(name="отключить", description="Скрыть вид МП, сохранив историю", extras={"access": "manager"})
    @app_commands.rename(kind="вид")
    @app_commands.describe(kind="Выберите вид МП из подсказок")
    async def disable_type(self, interaction: discord.Interaction, kind: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, self.service.store, "manager")
        await database_call(self.service.store, "disable_type", str(interaction.guild_id),
                            str(interaction.user.id), parse_event_type_id(kind))
        await interaction.edit_original_response(content="Вид МП отключён. История начислений сохранена.")

    @disable_type.autocomplete("kind")
    async def disable_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.type_choices(interaction, current)

    @app_commands.command(name="посмотреть", description="Посмотреть сохранённый отчёт")
    @app_commands.rename(number="номер")
    @app_commands.describe(number="Номер отчёта")
    async def view_report(self, interaction: discord.Interaction, number: app_commands.Range[int, 1]):
        await interaction.response.defer(ephemeral=True, thinking=True)
        report = await database_call(self.service.store, "report", str(interaction.guild_id), number)
        await interaction.edit_original_response(embed=report_embed(report), allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="редактировать", description="Исправить сохранённый отчёт МП", extras={"access": "admin"})
    @app_commands.rename(number="номер", kind="вид", date="дата", note="примечание",
                         clear_note="очистить-примечание", add="добавить", remove="убрать", outcome="итог",
                         clear_mvp="снять-mvp", points="очки", win_bonus="бонус-победы", mvp_bonus="бонус-mvp")
    @app_commands.describe(number="Номер сохранённого отчёта МП", kind="Выберите новый вид МП из подсказок",
                           date="ГГГГ-ММ-ДД ЧЧ:ММ по Москве", note="Новое примечание",
                           clear_note="Удалить текущее примечание", add="Добавить участника сервера",
                           remove="ID или упоминания удаляемых участников через пробел или запятую",
                           outcome="Исправить итог мероприятия", mvp="Выбрать MVP из нового состава",
                           clear_mvp="Снять MVP и его бонус", points="Новые базовые баллы каждому",
                           win_bonus="Дополнительные баллы каждому за победу",
                           mvp_bonus="Дополнительные баллы выбранному MVP")
    @app_commands.choices(outcome=[app_commands.Choice(name="Победа", value="win"),
                                  app_commands.Choice(name="Без победы", value="no_win"),
                                  app_commands.Choice(name="Без итога", value="none")])
    async def edit_report(self, interaction: discord.Interaction, number: app_commands.Range[int, 1],
                          kind: str | None = None, date: str | None = None,
                          note: app_commands.Range[str, 1, 300] | None = None, clear_note: bool = False,
                          add: discord.Member | None = None, remove: str | None = None,
                          outcome: str | None = None, mvp: discord.Member | None = None, clear_mvp: bool = False,
                          points: app_commands.Range[int, 0, 1000000] | None = None,
                          win_bonus: app_commands.Range[int, 0, 1000000] | None = None,
                          mvp_bonus: app_commands.Range[int, 0, 1000000] | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        store = self.service.store
        await require_access_async(interaction, store, "admin")
        guild_id = str(interaction.guild_id)
        report = await database_call(store, "report", guild_id, number)
        Store.require_editable_report(report)
        if (clear_note and note is not None) or (clear_mvp and mvp is not None):
            raise UserError("Выберите замену или очистку поля.")
        if any(member.bot for member in (add, mvp) if member is not None):
            raise UserError("Ботов нельзя добавлять в состав или выбирать как MVP.")

        candidate = dict(report)
        candidate.pop("last_edit", None)
        if kind is not None:
            event_type = await database_call(store, "event_type", guild_id, parse_event_type_id(kind))
            if not event_type:
                raise UserError("Выберите активный вид МП из подсказок.")
            candidate["type_name"] = event_type["name"]
        if date is not None:
            if not date:
                raise UserError("Укажите дату и время по Москве.")
            candidate["occurred_at"] = parse_event_date(date)
        if note is not None or clear_note:
            candidate["note"] = note.strip() if note is not None else ""

        removed = set()
        if remove is not None:
            for value in re.split(r"[\s,]+", remove.strip()):
                match = re.fullmatch(r"(?:<@!?([0-9]{17,20})>|([0-9]{17,20}))", value)
                if not match:
                    raise UserError("Для удаления укажите Discord ID или упоминание участника.")
                removed.add(match.group(1) or match.group(2))
        original_members = set(report["members"])
        if removed - original_members:
            raise UserError("В отчёте нет одного из участников, указанных для удаления.")
        added = {str(add.id)} if add else set()
        if added & removed:
            raise UserError("Участника нельзя одновременно добавить и убрать.")
        candidate["members"] = sorted((original_members - removed) | added)
        if outcome is not None:
            candidate["outcome"] = "" if outcome == "none" else outcome
        candidate["win_bonus"] = win_bonus if win_bonus is not None else (
            report["win_bonus"] if candidate["outcome"] == "win" else 0)
        base = report["points"] - report["win_bonus"] if points is None else points
        candidate["points"] = base + candidate["win_bonus"]
        if mvp is not None:
            candidate["mvp_id"] = str(mvp.id)
        elif clear_mvp or report["mvp_id"] in removed:
            candidate["mvp_id"] = None
        candidate["mvp_bonus"] = mvp_bonus if mvp_bonus is not None else (
            report["mvp_bonus"] if candidate["mvp_id"] else 0)
        Store.validate_report_edit(report, candidate)

        async def apply(current):
            # Проверяем только новые назначения. Ушедшие со временем игроки могут остаться в истории.
            new_members = {str(member.id) for member in (add, mvp) if member is not None}
            try:
                available = await asyncio.gather(*(current.guild.fetch_member(int(member)) for member in new_members))
            except discord.DiscordException as error:
                raise UserError("Не удалось подтвердить новых участников на сервере. Проверьте состав.") from error
            if any(member.bot for member in available):
                raise UserError("Ботов нельзя добавлять в состав или выбирать как MVP.")
            await require_access_async(current, store, "admin")
            saved = await database_call(store, "edit_report", guild_id, str(current.user.id), number, report, candidate)
            published = await self.service.update_report_card(current.guild, saved)
            message = f"Отчёт #{number} исправлен. Баллы пересчитаны."
            if not published:
                message += (f" Карточку обновить не удалось. Используйте /бот восстановить-операцию "
                            f"операция:Карточка отчёта номер:{number}.")
            return message

        before_total = report["points"] * len(report["members"]) + report["mvp_bonus"]
        after_total = candidate["points"] * len(candidate["members"]) + candidate["mvp_bonus"]
        await interaction.edit_original_response(
            content=(f"Редактирование отчёта #{number}. Участников: {len(report['members'])} → "
                     f"{len(candidate['members'])}. Всего баллов: {before_total} → {after_total}."),
            embed=report_embed(candidate), view=ConfirmAction(store, interaction, "admin", apply),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @edit_report.autocomplete("kind")
    async def edit_report_type_autocomplete(self, interaction: discord.Interaction, current: str):
        if interaction.guild is None or not interaction.permissions.administrator:
            return []
        return await self.type_choices(interaction, current)

    @app_commands.command(name="общие", description="Очки участников за всё время и текущую неделю", extras={"access": "admin"})
    @app_commands.rename(page="страница")
    @app_commands.describe(page="По 20 участников на страницу, сортировка по общим очкам")
    async def points_statistics(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 10000] = 1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Проверяем именно право администратора Discord: роль руководства сама по себе не даёт доступ.
        await require_access_async(interaction, self.service.store, "admin")
        period = week_range()
        rows = await database_call(self.service.store, "points_summary", str(interaction.guild_id), period, limit=21, offset=(page - 1) * 20)
        has_next = len(rows) > 20
        rows = rows[:20]
        lines = [f"{index}. <@{row['user_id']}> — всего **{row['total_points']}**, неделя **{row['week_points']}**"
                 for index, row in enumerate(rows, start=(page - 1) * 20 + 1)]
        if not lines:
            lines = ["Отчётов с участниками пока нет." if page == 1 else "На этой странице участников нет. Укажите меньший номер страницы."]
        embed = discord.Embed(title="МП • очки участников", colour=0x7289DA,
            description=f"**Текущая неделя:** {display_date(period[0])} — {display_date(period[1])} (Москва, конец не включён).\n"
            "Всего — очки за всё время. Отменённые отчёты не учитываются.\n\n" + "\n".join(lines))
        footer = f"Страница {page} • Сортировка по общим очкам"
        if has_next:
            footer += f" • Дальше: /баллы общие страница:{page + 1}"
        embed.set_footer(text=footer)
        await interaction.edit_original_response(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="премии", description="Открыть ведомость премий за неделю по рангам", extras={"access": "admin"})
    @app_commands.default_permissions(administrator=True)
    @app_commands.rename(bank="банк-денег", week="неделя",
                         rank6_min_mp="мп-для-6-ранга", rank6_min_points="баллы-для-6-ранга")
    @app_commands.describe(bank="Банк премий в целых долларах",
                           week="Текущая или прошлая неделя по Москве; по умолчанию прошлая",
                           rank6_min_mp="Минимум сыгранных МП для 6-го ранга",
                           rank6_min_points="Минимум баллов для 6-го ранга")
    @app_commands.choices(week=WEEKS)
    async def payout(self, interaction: discord.Interaction,
                     bank: app_commands.Range[int, 1, 1000000000], week: int = -1,
                     rank6_min_mp: app_commands.Range[int, 0, MAX_RANK_THRESHOLD] | None = None,
                     rank6_min_points: app_commands.Range[int, 0, MAX_RANK_THRESHOLD] | None = None):
        await open_ranked_payout(interaction, self.service.store, bank, week,
                                 rank6_min_mp=rank6_min_mp, rank6_min_points=rank6_min_points)

    @app_commands.command(name="отменить", description="Отменить отчёт и убрать начисление", extras={"access": "manager"})
    @app_commands.rename(number="номер", reason="причина")
    @app_commands.describe(number="Номер отчёта", reason="Почему отчёт отменён")
    async def cancel_report(self, interaction: discord.Interaction, number: app_commands.Range[int, 1], reason: app_commands.Range[str, 1, 300]):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, self.service.store, "manager")
        report = await database_call(self.service.store,'report',str(interaction.guild_id),number)
        async def apply(current):
            saved = await database_call(self.service.store,'cancel_report',str(current.guild_id),str(current.user.id),
                                        number,reason,expected=report)
            published = await self.service.update_cancelled(current.guild,saved)
            return f'Отчёт #{number} отменён; начисления исключены.' + ('' if published else ' Карточку обновить не удалось. Повторите /мп отменить с тем же номером.')
        if report['cancelled_at']:
            await interaction.edit_original_response(content=await apply(interaction))
            return
        total = report['points']*len(report['members']) + (report['mvp_bonus'] if report['mvp_id'] else 0)
        await interaction.edit_original_response(
            content=f'Отмена отчёта #{number}: будет исключено **{total} баллов** у **{len(report["members"])} участников**.\nПричина: {discord.utils.escape_markdown(reason)}',
            view=ConfirmAction(self.service.store,interaction,'manager',apply),allowed_mentions=discord.AllowedMentions.none())


@app_commands.guild_only()
class StatisticsCommands(app_commands.Group):
    def __init__(self, service: EventService):
        super().__init__(name="баллы", description="Баллы, рейтинг и премии семьи")
        self.service = service

    @app_commands.command(name="мои", description="Ваши очки и количество МП")
    @app_commands.rename(week="неделя")
    @app_commands.describe(week="Период по московскому времени")
    @app_commands.choices(week=WEEKS)
    async def personal(self, interaction: discord.Interaction, week: int = 0):
        await interaction.response.defer(ephemeral=True, thinking=True)
        period = week_range(week)
        rows = await database_call(self.service.store, "statistics", str(interaction.guild_id), period,
                                   str(interaction.user.id), 20, 0)
        content = f"**Ваше участие**\n{display_date(period[0])} — {display_date(period[1])} (Москва, конец не включён)\n"
        for row in rows:
            content += f"<@{row['user_id']}> — **{row['points']}** очк., МП: {row['events']}\n"
        if not rows:
            content += "Начислений за этот период нет."
        await interaction.edit_original_response(content=content, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="рейтинг", description="Рейтинг участников семьи")
    @app_commands.rename(week="неделя", page="страница")
    @app_commands.describe(week="Период по московскому времени", page=f"По {RANKING_PAGE_SIZE} участников на страницу")
    @app_commands.choices(week=WEEKS)
    async def ranking(self, interaction: discord.Interaction, week: int = 0, page: app_commands.Range[int, 1, 10000] = 1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = RankingView(self.service.store, interaction, week_range(week))
        await view.show(interaction.edit_original_response, page)


def install_commands(tree: app_commands.CommandTree, service: EventService, guild_id: int):
    """Команды устанавливаются локально; публикация в Discord выполняется отдельно deploy.py."""
    guild = discord.Object(id=guild_id)
    events = EventCommands(service)
    points = StatisticsCommands(service)
    for command in (events.points_statistics, events.payout):
        events.remove_command(command.name)
        points.add_command(command)
    tree.add_command(events, guild=guild)
    tree.add_command(points, guild=guild)
    bot_group = command_group(tree, guild_id, 'бот', 'Настройки, состояние и служебные отчёты бота')

    @bot_group.command(name="настройки", description="Начальная настройка бота семьи", extras={"access": "admin"})
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.rename(channel="канал")
    @app_commands.describe(channel="Канал публикации отчётов; роли выбираются в меню после команды")
    async def settings(interaction: discord.Interaction, channel: discord.TextChannel):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, service.store, "admin")
        await service.channel(interaction.guild, str(channel.id))
        current = await database_call(service.store, "settings", str(interaction.guild_id))
        view = SettingsView(service, interaction, channel, current)
        await interaction.edit_original_response(**view.payload())

    # Discord требует подкоманды у группы: общая справка теперь /инфо общее.
    info_group = app_commands.Group(name="инфо", description="Справка по командам семьи, фарму и премиям", guild_only=True)
    tree.add_command(info_group, guild=guild)

    @info_group.command(name="общее", description="Команды участников и организаторов: описание, параметры и права")
    @app_commands.guild_only()
    async def info_command(interaction: discord.Interaction):
        await send_info(interaction, tree, service.store)

    @info_group.command(name="фарм", description="Цены скупщиков, подписки на товары и уведомления")
    @app_commands.guild_only()
    async def farm_info_command(interaction: discord.Interaction):
        await send_farm_info(interaction, service.store)

    @info_group.command(name="премии", description="Порядок расчёта, выдачи и подтверждения премий")
    @app_commands.guild_only()
    async def payout_info_command(interaction: discord.Interaction):
        await send_payout_info(interaction)

    @info_group.command(name="админ", description="Настройки, управление МП, анонсы и отчёты для руководства и администраторов", extras={"access": "manager"})
    @app_commands.guild_only()
    async def admin_info_command(interaction: discord.Interaction):
        await send_admin_info(interaction, tree, service.store)

    @tree.command(name="команды", description="Сгруппированный список всех команд без описаний", guild=guild, extras={"access": "all"})
    @app_commands.guild_only()
    async def command_list(interaction: discord.Interaction):
        await send_command_list(interaction, tree)

    @tree.command(name="помощь", description="Тематическая справка по командам бота", guild=guild)
    @app_commands.guild_only()
    async def help_command(interaction: discord.Interaction):
        await send_help_menu(interaction, tree, service.store)


    @bot_group.command(name="статус", description="Сообщить в текущий чат, что бот запущен и готов к работе", extras={"access": "all"})
    @app_commands.guild_only()
    async def status_command(interaction: discord.Interaction):
        # Публичный ответ отправляется только по команде участника, без массовых упоминаний.
        await interaction.response.send_message(
            "🟢 **LaFamily Bot запущен и готов к работе!**\n"
            f"**Версия:** {VERSION}\n"
            f"**Последнее обновление:** {LATEST_UPDATE}\n\n"
            "Команды и права: `/инфо общее` · Скупщики и подписки: `/инфо фарм`.",
            allowed_mentions=discord.AllowedMentions.none())


    start_group = app_commands.Group(name="старт", description="Первые шаги участника и настройка администратором")
    tree.add_command(start_group, guild=guild)

    @start_group.command(name="участник", description="Короткое знакомство с ботом: первые шаги для новичка", extras={"access": "all"})
    @app_commands.guild_only()
    async def start_command(interaction: discord.Interaction):
        # Личное приветствие без административных инструкций и полного каталога команд.
        embed = discord.Embed(title="👋 Добро пожаловать в LaFamily!", colour=0x43B581,
            description="Я помогаю учитывать участие в жизни семьи и находить выгодные цены. Вот с чего начать:")
        embed.add_field(name="1 · Приведи ник в порядок", value=
            "Формат: `Name Surname | Static ID`.\nПример: `Sin Bertoni | 15096`. Должность перед именем допустима.", inline=False)
        embed.add_field(name="2 · Участвуй и получай баллы", value=
            "Ходи на МП — организатор добавит тебя в отчёт. Самостоятельно подавать отчёт об участии не нужно.\n"
            "Собрал коровник? Введи `/коровник сбор` и укажи сумму, например `+157к`. "
            "Без выбора участника баллы получишь ты.", inline=False)
        embed.add_field(name="3 · Посмотри свои результаты", value=
            "`/баллы мои` — твои баллы за выбранную неделю.\n"
            "`/баллы рейтинг` — результаты участников семьи. `/баллы история` — начисления и отмены. "
            "`/участник профиль` — общие результаты и MVP.", inline=False)
        embed.add_field(name="4 · Лови выгодные цены", value=
            "`/скупщик подписки` → отметь нужные товары → **Подтвердить**.\n"
            "Выбери порог обычной цены: 95–100% или максимум, для всех товаров или каждого отдельно. "
            "В той же команде можно изменить подписки или отключить их.", inline=False)
        embed.add_field(name="Если хочется разобраться подробнее", value=
            "📋 `/команды` — список всех команд по разделам без описаний.\n"
            "🌾 `/инфо фарм` — цены и подписки.\n"
            "📖 `/помощь` — тематическая справка. `/инфо общее` — команды участников и организаторов.\n"
            "🛠️ Администраторам и руководству: `/инфо админ` — настройки и управление ботом.\n"
            "Не хватает доступа? Обратись к руководству семьи.", inline=False)
        embed.set_footer(text="Это сообщение видишь только ты. Вернуться к нему можно командой /старт участник.")
        await interaction.response.send_message(embed=embed, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @start_group.command(name="админ", description="Порядок настройки бота с нуля после передеплоя", extras={"access": "admin"})
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def admin_start(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await require_access_async(interaction, service.store, "admin")
        await interaction.edit_original_response(embeds=admin_setup_guide(),
                                                 allowed_mentions=discord.AllowedMentions.none())
