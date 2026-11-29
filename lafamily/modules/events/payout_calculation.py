"""Целочисленный расчёт премий из снимка ведомости."""

from lafamily.errors import UserError

RANK_WEIGHTS = {6: 3, 5: 2}
RANKS = tuple(RANK_WEIGHTS)
MAX_RANK_THRESHOLD = 1_000_000_000


def validate_payout_bank(bank: int) -> None:
    if type(bank) is not int or not 1 <= bank <= 1_000_000_000:
        raise UserError("Банк денег: целое число от 1 до 1 000 000 000 долларов.")


def ranked_payout_preview(bank: int, rows: list[dict]) -> list[dict]:
    from lafamily.modules.events.payouts import allocate_bank

    validate_payout_bank(bank)
    # 3 и 2 дают ровно то же отношение, что 1,5 и 1, без округления баллов.
    weighted_rows = [
        dict(user_id=row["user_id"], points=row["points"] * RANK_WEIGHTS[row["rank"]])
        for row in rows if row["rank"] in RANK_WEIGHTS and not row["excluded"] and row["points"] > 0
    ]
    amounts = {row["user_id"]: row["amount"] for row in allocate_bank(bank, weighted_rows)} if weighted_rows else {}
    return [dict(row, amount=amounts.get(row["user_id"])) for row in rows]
