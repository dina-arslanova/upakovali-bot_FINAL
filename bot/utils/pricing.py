"""Чистые алгоритмы: тип упаковки, фитмент, скидки, парсинг, форматирование.

Никаких хардкод-таблиц цен или коробок — всё это теперь приходит из МойСклад.
"""

from __future__ import annotations

import logging
import math
import re


logger = logging.getLogger(__name__)


MAX_PACK_SIZE = 200  # сантиметры


def _round_to_nearest_10(value: float) -> int:
    """Арифметическое округление «половина вверх» до ближайшего десятка.

    Не используем встроенный round() — он делает banker's rounding
    (round half to even): round(4.5)=4, round(2.5)=2. Для нашей задачи
    45 → 50, 25 → 30, 55 → 60.
    """
    if value < 0:
        return -_round_to_nearest_10(-value)
    return int(math.floor(value / 10 + 0.5) * 10)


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
    logger.info(
        "[wrap-type] input: l=%s w=%s h=%s | max_side=%s | rounded=%s | "
        "min_side=%s | type=%s",
        length, width, height, max_side, size, min_side, wrap_type,
    )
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
    Парсит «30 20 15», «30x20x15», «30х20х15», «41 30,5 10,5» и т.п. → (l, w, h).

    Запятая: если стоит между цифрами без пробела — это десятичный разделитель
    («30,5»). Если вокруг неё пробел/нет второй цифры — разделитель тройки.
    Возвращает None, если формат не распознан.
    """
    cleaned = re.sub(r"[xх×*]+", " ", text.strip(), flags=re.IGNORECASE)

    def _try(tokens: list[str]) -> tuple[float, float, float] | None:
        if len(tokens) != 3:
            return None
        try:
            vals = [float(p.replace(",", ".")) for p in tokens]
        except ValueError:
            return None
        if any(v <= 0 for v in vals):
            return None
        return vals[0], vals[1], vals[2]

    # Попытка 1 — пробелы разделяют тройку, запятые внутри токенов = десятичные.
    result = _try(cleaned.split())
    if result is not None:
        return result
    # Попытка 2 — трактуем запятые как разделители («30,20,15» или «30, 20, 15»).
    return _try(re.sub(r",+", " ", cleaned).split())


def format_price(price: int | float) -> str:
    """11450 → '11 450'."""
    return f"{int(price):,}".replace(",", " ")


def get_box_type_display(box_type: str) -> str:
    return "Плоская" if box_type == "flat" else "Кубовая"
