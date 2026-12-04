"""Данные черновика отделены от интерфейса Discord и проверяются без подключения."""

from dataclasses import dataclass, field
import re
from uuid import uuid4

from lafamily.errors import UserError

DIRECT_REPORT_REQUEST_PREFIX = "mp-direct:"


def new_direct_report_request_id() -> str:
    return DIRECT_REPORT_REQUEST_PREFIX + str(uuid4())


def parse_event_type_id(kind: str) -> int:
    kind_id = int(kind) if re.fullmatch(r"[0-9]{1,19}", kind) else 0
    if not 0 < kind_id <= 2**63 - 1:
        raise UserError("Выберите активный вид МП из подсказок.")
    return kind_id


@dataclass
class Draft:
    guild_id: str
    organizer_id: str
    channel_id: str
    type_id: int
    type_name: str
    points: int
    occurred_at: str
    note: str = ""
    members: list[str] = field(default_factory=list)
    request_id: str = field(default_factory=lambda: str(uuid4()))

    voice_channel_id: str | None = None
    # Снимок настроек: изменение ставок не меняет открытый черновик.
    outcome: str = ""
    win_bonus: int = 0
    mvp_id: str | None = None
    mvp_bonus: int = 0
    # Доступные награды фиксируются отдельно от выбранных начислений.
    win_enabled: bool = False
    available_win_bonus: int = 0
    available_mvp_bonus: int = 0
    duplicate_ack: str = ''
    enforce_duplicates: bool = False

    @property
    def is_direct(self) -> bool:
        return self.request_id.startswith(DIRECT_REPORT_REQUEST_PREFIX)
