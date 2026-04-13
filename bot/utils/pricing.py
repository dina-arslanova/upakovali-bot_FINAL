"""Логика расчёта стоимости упаковки и подбора коробок."""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# --- Таблица цен: упаковка бумага+лента (плоские) ---

FLAT_WRAP_PRICES: list[dict] = [
    {"code": "87442", "size": 10, "retail": 570, "from_30": 513, "from_100": 456, "length": 10, "width": 10, "height": 5},
    {"code": "87451", "size": 20, "retail": 680, "from_30": 612, "from_100": 544, "length": 20, "width": 20, "height": 10},
    {"code": "87399", "size": 30, "retail": 1030, "from_30": 927, "from_100": 824, "length": 30, "width": 30, "height": 15},
    {"code": "87389", "size": 40, "retail": 1140, "from_30": 1026, "from_100": 912, "length": 40, "width": 40, "height": 20},
    {"code": "87397", "size": 50, "retail": 1830, "from_30": 1647, "from_100": 1464, "length": 50, "width": 50, "height": 25},
    {"code": "87411", "size": 60, "retail": 2060, "from_30": 1854, "from_100": 1648, "length": 60, "width": 60, "height": 30},
    {"code": "87390", "size": 70, "retail": 2290, "from_30": 2061, "from_100": 1832, "length": 70, "width": 70, "height": 35},
    {"code": "87425", "size": 80, "retail": 2640, "from_30": 2376, "from_100": 2112, "length": 80, "width": 80, "height": 40},
    {"code": "87420", "size": 90, "retail": 2750, "from_30": 2475, "from_100": 2200, "length": 90, "width": 90, "height": 45},
    {"code": "87432", "size": 100, "retail": 3670, "from_30": 3303, "from_100": 2936, "length": 100, "width": 100, "height": 50},
    {"code": "87419", "size": 110, "retail": 3900, "from_30": 3510, "from_100": 3120, "length": 110, "width": 110, "height": 55},
    {"code": "87429", "size": 120, "retail": 4250, "from_30": 3825, "from_100": 3400, "length": 120, "width": 120, "height": 60},
    {"code": "87450", "size": 130, "retail": 4360, "from_30": 3924, "from_100": 3488, "length": 130, "width": 130, "height": 65},
    {"code": "87443", "size": 140, "retail": 4710, "from_30": 4239, "from_100": 3768, "length": 140, "width": 140, "height": 70},
    {"code": "87448", "size": 150, "retail": 6550, "from_30": 5895, "from_100": 5240, "length": 150, "width": 150, "height": 75},
    {"code": "87422", "size": 160, "retail": 6780, "from_30": 6102, "from_100": 5424, "length": 160, "width": 160, "height": 80},
    {"code": "87439", "size": 170, "retail": 7350, "from_30": 6615, "from_100": 5880, "length": 170, "width": 170, "height": 85},
    {"code": "87455", "size": 180, "retail": 7470, "from_30": 6723, "from_100": 5976, "length": 180, "width": 180, "height": 90},
    {"code": "87384", "size": 190, "retail": 8040, "from_30": 7236, "from_100": 6432, "length": 190, "width": 190, "height": 95},
    {"code": "87438", "size": 200, "retail": 8730, "from_30": 7857, "from_100": 6984, "length": 200, "width": 200, "height": 100},
]

# --- Таблица цен: упаковка бумага+лента (кубовые) ---

CUBE_WRAP_PRICES: list[dict] = [
    {"code": "87461", "size": 10, "retail": 740, "from_30": 666, "from_100": 592, "length": 10, "width": 10, "height": 10},
    {"code": "87471", "size": 20, "retail": 1130, "from_30": 1017, "from_100": 904, "length": 20, "width": 20, "height": 20},
    {"code": "87470", "size": 30, "retail": 1890, "from_30": 1701, "from_100": 1512, "length": 30, "width": 30, "height": 30},
    {"code": "87475", "size": 40, "retail": 2770, "from_30": 2493, "from_100": 2216, "length": 40, "width": 40, "height": 40},
    {"code": "87466", "size": 50, "retail": 3520, "from_30": 3168, "from_100": 2816, "length": 50, "width": 50, "height": 50},
    {"code": "87474", "size": 60, "retail": 4160, "from_30": 3744, "from_100": 3328, "length": 60, "width": 60, "height": 60},
    {"code": "87476", "size": 70, "retail": 5040, "from_30": 4536, "from_100": 4032, "length": 70, "width": 70, "height": 70},
    {"code": "87463", "size": 80, "retail": 5800, "from_30": 5220, "from_100": 4640, "length": 80, "width": 80, "height": 80},
    {"code": "87464", "size": 90, "retail": 5910, "from_30": 5319, "from_100": 4728, "length": 90, "width": 90, "height": 90},
    {"code": "87467", "size": 100, "retail": 8080, "from_30": 7272, "from_100": 6464, "length": 100, "width": 100, "height": 100},
    {"code": "87478", "size": 110, "retail": 8580, "from_30": 7722, "from_100": 6864, "length": 110, "width": 110, "height": 110},
    {"code": "87472", "size": 120, "retail": 9340, "from_30": 8406, "from_100": 7472, "length": 120, "width": 120, "height": 120},
    {"code": "87477", "size": 130, "retail": 9450, "from_30": 8505, "from_100": 7560, "length": 130, "width": 130, "height": 130},
    {"code": "87460", "size": 140, "retail": 10360, "from_30": 9324, "from_100": 8288, "length": 140, "width": 140, "height": 140},
    {"code": "87473", "size": 150, "retail": 14400, "from_30": 12960, "from_100": 11520, "length": 150, "width": 150, "height": 150},
    {"code": "87459", "size": 160, "retail": 14910, "from_30": 13419, "from_100": 11928, "length": 160, "width": 160, "height": 160},
    {"code": "87465", "size": 170, "retail": 16170, "from_30": 14553, "from_100": 12936, "length": 170, "width": 170, "height": 170},
    {"code": "87468", "size": 180, "retail": 16430, "from_30": 14787, "from_100": 13144, "length": 180, "width": 180, "height": 180},
    {"code": "87462", "size": 190, "retail": 17690, "from_30": 15921, "from_100": 14152, "length": 190, "width": 190, "height": 190},
    {"code": "87469", "size": 200, "retail": 19210, "from_30": 17289, "from_100": 15368, "length": 200, "width": 200, "height": 200},
]

# --- Дизайны коробок (загружаются из JSON) ---

BOX_DESIGNS: list[dict] = []

# Максимальный размер
MAX_BOX_SIZE = 200


def load_box_designs_from_file(file_path: str = "data/box_designs.json") -> None:
    """Загружает дизайны коробок из JSON-файла."""
    global BOX_DESIGNS
    path = Path(file_path)
    if not path.exists():
        logger.warning("Файл дизайнов коробок не найден: %s", file_path)
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        BOX_DESIGNS = data if isinstance(data, list) else []
        logger.info("Загружено дизайнов коробок: %d", len(BOX_DESIGNS))
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Ошибка загрузки дизайнов коробок: %s", e)
        BOX_DESIGNS = []


def _round_to_nearest_10(value: float) -> int:
    """
    Арифметическое округление до ближайшего кратного 10.
    Остаток 0-4 -> вниз, 5-9 -> вверх.
    """
    return round(value / 10) * 10


def find_box_type_and_size(length: float, width: float, height: float) -> dict:
    """
    Определяет тип (плоский/кубовый) и нужный размер.

    1. max_side -> округлить до кратного 10
    2. Если min_side < rounded_size/2 -> плоский, иначе -> кубовый
    """
    sides = [length, width, height]
    max_side = max(sides)
    min_side = min(sides)
    rounded_size = _round_to_nearest_10(max_side)

    if rounded_size < 10:
        rounded_size = 10

    box_type = "flat" if min_side <= rounded_size / 2 else "cube"

    return {
        "type": box_type,
        "size": rounded_size,
        "max_side": max_side,
        "min_side": min_side,
    }


def gift_fits_in_box(
    gift_dims: tuple[float, float, float],
    box: dict,
) -> bool:
    """Проверяет, влезет ли подарок в коробку с учётом поворота."""
    gift_sorted = sorted(gift_dims, reverse=True)
    box_sorted = sorted([box["length"], box["width"], box["height"]], reverse=True)
    return all(b >= d for b, d in zip(box_sorted, gift_sorted))


# --- Подбор упаковки бумага+лента ---

def find_wrap_price(wrap_type: str, required_size: int) -> dict | None:
    """
    Находит запись в таблице цен на упаковку бумага+лента.
    Если точного размера нет — берёт следующий вверх.
    """
    prices = FLAT_WRAP_PRICES if wrap_type == "flat" else CUBE_WRAP_PRICES
    for entry in sorted(prices, key=lambda e: e["size"]):
        if entry["size"] >= required_size:
            return entry
    return None


def get_wrap_prices_from_size(wrap_type: str, min_size: int) -> list[dict]:
    """Возвращает все записи упаковки начиная с min_size и выше."""
    prices = FLAT_WRAP_PRICES if wrap_type == "flat" else CUBE_WRAP_PRICES
    return [e for e in sorted(prices, key=lambda e: e["size"]) if e["size"] >= min_size]


# --- Подбор коробок (дизайны) ---

def get_box_designs_for_size(box_type: str, size: int) -> list[dict]:
    """Возвращает все дизайны коробок нужного типа и размера."""
    return [
        d for d in BOX_DESIGNS
        if d["box_type"] == box_type and d["size"] == size
    ]


def get_box_design_by_id(design_id: str) -> dict | None:
    """Находит дизайн коробки по ID."""
    for d in BOX_DESIGNS:
        if d["id"] == design_id:
            return d
    return None


def select_box_for_gift(
    gift_dims: tuple[float, float, float],
) -> dict | None:
    """
    Подбирает размер коробки для подарка.
    Возвращает {"type": ..., "size": ...} или None если > MAX_BOX_SIZE.
    """
    info = find_box_type_and_size(*gift_dims)
    if info["size"] > MAX_BOX_SIZE:
        return None
    return info


# --- Ценообразование ---

def get_unit_price(item: dict, quantity: int) -> int:
    """Возвращает цену за штуку с учётом тира количества."""
    if quantity >= 100:
        return item["from_100"]
    elif quantity >= 30:
        return item["from_30"]
    return item["retail"]


def get_price_tier_name(quantity: int) -> str:
    """Возвращает название ценового тира."""
    if quantity >= 100:
        return "from_100"
    elif quantity >= 30:
        return "from_30"
    return "retail"


# --- Парсинг и форматирование ---

def parse_dimensions(text: str) -> tuple[float, float, float] | None:
    """
    Парсит размеры из текстового ввода.
    Поддерживает: пробел, запятую, 'x', 'х' (кириллическая), '*', '×'.
    """
    import re
    cleaned = re.sub(r"[,xх×*]+", " ", text.strip(), flags=re.IGNORECASE)
    parts = cleaned.split()
    if len(parts) != 3:
        return None
    try:
        values = [float(p.replace(",", ".")) for p in parts]
    except ValueError:
        return None
    if any(v <= 0 or v > 200 for v in values):
        return None
    return values[0], values[1], values[2]


def format_price(price: int | float) -> str:
    """Форматирует цену с разделителем тысяч. 11450 -> '11 450'."""
    return f"{int(price):,}".replace(",", " ")


def get_box_type_display(box_type: str) -> str:
    """Возвращает человекочитаемое название типа."""
    return "Плоская" if box_type == "flat" else "Кубовая"
