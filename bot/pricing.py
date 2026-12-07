from decimal import Decimal, ROUND_CEILING


def round_money_up(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_CEILING)


def round_cny_up(value: Decimal) -> Decimal:
    step = Decimal("0.5") if value < Decimal("30") else Decimal("1")
    return (value / step).quantize(Decimal("1"), rounding=ROUND_CEILING) * step


def cny_to_byn(value: Decimal) -> Decimal:
    return round_money_up(value * Decimal("0.495") * Decimal("1.10"))


def line_amounts(item: dict[str, str]) -> dict[str, Decimal]:
    currency = item["currency"]
    total = Decimal(item["price"]) * int(item["quantity"])
    if currency == "CNY":
        return {"CNY": round_cny_up(total), "BYN": cny_to_byn(total)}
    return {currency: round_money_up(total)}


def order_amounts(items: list[dict[str, str]], *, payable_only: bool = False) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for item in items:
        for currency, amount in line_amounts(item).items():
            if payable_only and currency == "CNY":
                continue
            totals[currency] = totals.get(currency, Decimal("0")) + amount
    return totals
