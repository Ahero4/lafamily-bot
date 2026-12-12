"""Собирает справочник из дерева команд и текстов /помощь без подключения к Discord."""

import argparse
import asyncio
from pathlib import Path

import discord

from lafamily.bot import FamilyBot
from lafamily.config import Config
from lafamily.storage.database import Store
from lafamily.help_topics import HELP_TOPICS, help_topic_for, validate_help_topics
from lafamily.info import ACCESS_LABELS, command_usage, registered_help_commands
from lafamily.info_guides import COMMAND_GUIDES

GUIDE_PATH = Path(__file__).resolve().parents[1] / "docs" / "BOT_GUIDE.md"
FIXTURE_GUILD = 111111111111111111


def render_guide(tree, guild_id):
    guild = discord.Object(id=guild_id)
    context_commands = [
        command.name
        for kind in (discord.AppCommandType.user, discord.AppCommandType.message)
        for scope in (None, guild)
        for command in tree.get_commands(guild=scope, type=kind)
    ]
    if context_commands:
        raise ValueError(f"Добавьте описание команд контекстного меню: {context_commands!r}")
    commands = registered_help_commands(tree, guild_id)
    paths = {command.qualified_name for command in commands}
    validate_help_topics(paths)
    missing = paths - COMMAND_GUIDES.keys()
    empty = {path for path in paths & COMMAND_GUIDES.keys() if not COMMAND_GUIDES[path].strip()}
    obsolete = COMMAND_GUIDES.keys() - paths
    if missing or empty or obsolete:
        raise ValueError(f"Нет описания: {sorted(missing | empty)}. Лишние описания: {sorted(obsolete)}.")

    grouped = {key: [] for key in HELP_TOPICS}
    for command in commands:
        grouped[help_topic_for(command.qualified_name)].append(command)

    lines = [
        "# Справочник LaFamily Bot",
        "",
        "Откройте `/помощь` на сервере семьи. Кнопки ведут к сценариям и командам по темам.",
        "Здесь собраны все зарегистрированные slash-команды, включая служебные команды с ограниченной видимостью.",
        "",
        "`<параметр>` обязателен, `[параметр]` можно пропустить. Если команда требует дополнительных прав или",
        "настройки канала, это указано в описании. Время в сценариях расписания и недельных отчётов — московское.",
        "",
        f"Всего команд: **{len(commands)}**.",
        "",
        "## Разделы",
        "",
    ]
    for key, (title, _, _) in HELP_TOPICS.items():
        lines.append(f"- [{title}](#{key})")

    for key, (title, description, workflow) in HELP_TOPICS.items():
        if not grouped[key]:
            raise ValueError(f"Пустой раздел справки: {key}")
        lines += ["", f'<a id="{key}"></a>', f"## {title}", "", description, ""]
        lines += [workflow, ""]
        for command in sorted(grouped[key], key=lambda item: item.qualified_name):
            path = command.qualified_name
            access = ACCESS_LABELS[command.extras.get("access", "all")]
            lines += [f"### `/{path}`", "", f"`{command_usage(command)}`", "", f"**Доступ** — {access}."]
            if command.extras.get("hidden"):
                lines.append("Служебная команда. В `/помощь` видна только при наличии права на её выполнение.")
            lines += ["", COMMAND_GUIDES[path], ""]
            if command.description != "…":
                lines += [f"**В списке команд Discord** — {command.description.rstrip('.')}.", ""]
            for parameter in command.parameters:
                details = []
                if parameter.description and parameter.description != "…":
                    details.append(parameter.description.rstrip("."))
                if parameter.choices:
                    details.append("Варианты — " + ", ".join(choice.name for choice in parameter.choices))
                if parameter.autocomplete:
                    details.append("Выбор из подсказок Discord")
                if parameter.default is not None and parameter.default is not discord.utils.MISSING:
                    default = next(
                        (choice.name for choice in parameter.choices if choice.value == parameter.default),
                        parameter.default,
                    )
                    if isinstance(default, bool):
                        default = "Да" if default else "Нет"
                    details.append(f"По умолчанию — `{default}`")
                unit = " знаков" if parameter.type == discord.AppCommandOptionType.string else ""
                if parameter.min_value is not None:
                    details.append(f"Минимум — {parameter.min_value}{unit}")
                if parameter.max_value is not None:
                    details.append(f"Максимум — {parameter.max_value}{unit}")
                if details:
                    lines.append(f"- `{parameter.display_name}` — {'. '.join(details)}.")
            if lines[-1]:
                lines.append("")

    lines += [
        "---",
        "",
        "Справочник собирается из действующего дерева команд, `lafamily/help_topics.py` и `lafamily/info_guides.py`.",
    ]
    return "\n".join(lines) + "\n"


async def guide_from_registered_bot():
    store = Store(":memory:")
    try:
        bot = FamilyBot(Config("offline-help", FIXTURE_GUILD + 1, FIXTURE_GUILD, Path(":memory:")), store)
        try:
            return render_guide(bot.tree, FIXTURE_GUILD)
        finally:
            await bot.close()
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="проверить, что сохранённый справочник совпадает с кодом")
    args = parser.parse_args()
    guide = asyncio.run(guide_from_registered_bot())
    if args.check:
        if not GUIDE_PATH.is_file() or GUIDE_PATH.read_text(encoding="utf-8") != guide:
            parser.exit(1, "Обновите справочник: python -m tools.render_help_guide\n")
        print("Справочник команд актуален.")
    else:
        GUIDE_PATH.parent.mkdir(exist_ok=True)
        GUIDE_PATH.write_text(guide, encoding="utf-8", newline="\n")
        print(f"Обновлён {GUIDE_PATH.name}.")


if __name__ == "__main__":
    main()
