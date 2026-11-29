"""Расчёт недельной премии без изменения баллов и перевода игровых денег."""
from lafamily.errors import UserError


def allocate_bank(bank: int, rows: list[dict]) -> list[dict]:
    if type(bank) is not int or not 1 <= bank <= 1_000_000_000:
        raise UserError("Банк денег: целое число от 1 до 1 000 000 000 долларов.")
    eligible = [dict(row) for row in rows if row['points'] > 0]
    total = sum(row['points'] for row in eligible)
    if not total:
        raise UserError("За выбранную неделю нет положительных баллов. Банк не распределён.")
    # Целочисленная арифметика исключает ошибки float. Метод наибольших остатков
    # распределяет весь банк; ID служит стабильным порядком при равных остатках.
    for row in eligible:
        row['amount'], row['remainder'] = divmod(bank * row['points'], total)
    left = bank - sum(row['amount'] for row in eligible)
    ordered = sorted(eligible, key=lambda row: (-row['remainder'], int(row['user_id'])))
    for row in ordered[:left]:
        row['amount'] += 1
    return sorted(eligible, key=lambda row: (-row['points'], int(row['user_id'])))
