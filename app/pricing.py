"""Расчёт цен. Все суммы считаем в нанотонах (1 TON = 1 000 000 000 нанотон),
чтобы не было ошибок округления."""
from decimal import Decimal, ROUND_HALF_UP

NANO = 10**9


def ton_to_nano(ton) -> int:
    return int((Decimal(str(ton)) * NANO).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def nano_to_ton(nano: int) -> str:
    s = (Decimal(nano) / NANO).normalize()
    return format(s, "f")


def username_price(name: str) -> float:
    """Цена юзернейма за сутки: короче имя — дороже."""
    n = len(name)
    if n <= 5:
        return 0.5
    if n == 6:
        return 0.4
    if n <= 8:
        return 0.3
    return 0.2


def rental_total_nano(price_per_day_ton, days: int) -> int:
    """Итоговая стоимость = цена за сутки × количество суток."""
    if days < 1:
        raise ValueError("срок должен быть не меньше 1 суток")
    return ton_to_nano(price_per_day_ton) * days
