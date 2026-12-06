from decimal import Decimal, ROUND_CEILING


def round_money_up(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_CEILING)


def round_cny_up(value: Decimal) -> Decimal:
    step = Decimal("0.5") if value < Decimal("30") else Decimal("1")
    return (value / step).quantize(Decimal("1"), rounding=ROUND_CEILING) * step


def cny_to_byn(value: Decimal) -> Decimal:
    return round_money_up(value * Decimal("0.495") * Decimal("1.10"))
