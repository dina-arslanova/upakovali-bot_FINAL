"""Чистые алгоритмы: тип упаковки, фитмент, скидки, парсинг, форматирование.

Никаких хардкод-таблиц цен или коробок — всё это теперь приходит из МойСклад.
"""

from __future__ import annotations

import re


MAX_PACK_SIZE = 200  # сантиметры


def _round_to_nearest_10(value: float) -> int:
    """Арифметическое округление до ближайшего десятка (0-4 вниз, 5-9 вверх)."""
    return int(round(value / 10) * 10)


def determine_wrap_type(
    length: float, width: float, height: float
) -> tuple[str, int]:
    """
    Определяет тип упаковки бумагой и нужный размер услуги.

    Правило:
    - Если min_side < rounded_max_side / 2 → плоская («flat»).
    - Иначе → кубовая («cube»).
    - Размер = max_side, округлённый до 10 (минимум 10).

    Возвращает ("flat"|"cube", size_int).
    """
    sides = [length, width, height]
    max_side = max(sides)
    min_side = min(sides)
    size = max(_round_to_nearest_10(max_side), 10)
    wrap_type = "flat" if min_side < size / 2 else "cube"
    return wrap_type, size


def box_fits(
    gift: tuple[float, float, float], box: tuple[float, float, float]
) -> bool:
    """Подарок входит в коробку с учётом поворота (сортировка по убыванию)."""
    gift_sorted = sorted(gift, reverse=True)
    box_sorted = sorted(box, reverse=True)
    return all(b >= g for b, g in zip(box_sorted, gift_sorted))


def calculate_price(base_price: float, quantity: int) -> float:
    """
    Цена за штуку с учётом скидки по количеству.
    ≥100 шт → −20%, ≥30 шт → −10%, иначе базовая.
    base_price = «цена продажи» из МС.
    """
    if base_price <= 0:
        return 0.0
    if quantity >= 100:
        return round(base_price * 0.8, 2)
    if quantity >= 30:
        return round(base_price * 0.9, 2)
    return base_price


def parse_dimensions(text: str) -> tuple[float, float, float] | None:
    """
    Парсит «30 20 15», «30x20x15», «30х20х15» и т.п. → (l, w, h).
    Возвращает None, если формат не распознан.
    """
    cleaned = re.sub(r"[,xх×*]+", " ", text.strip(), flags=re.IGNORECASE)
    parts = cleaned.split()
    if len(parts) != 3:
        return None
    try:
        values = [float(p.replace(",", ".")) for p in parts]
    except ValueError:
        return None
    if any(v <= 0 for v in values):
        return None
    return values[0], values[1], values[2]


def format_price(price: int | float) -> str:
    """11450 → '11 450'."""
    return f"{int(price):,}".replace(",", " ")


def get_box_type_display(box_type: str) -> str:
    return "Плоская" if box_type == "flat" else "Кубовая"
