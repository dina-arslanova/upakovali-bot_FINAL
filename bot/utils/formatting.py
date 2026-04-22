"""Форматирование названий и строк для показа пользователю."""

from __future__ import annotations

import re


# Префиксы бумаги — удаляем с начала строки (регистр и пробелы произвольные).
_PAPER_PREFIX_RE = re.compile(
    r"^\s*упаковочная\s+бумага\s*[,\-–—]?\s*",
    re.IGNORECASE,
)

# Суффиксы бумаги — срезаем с хвоста строки. Применяются в цикле, пока
# строка продолжает меняться. Порядок: сначала «тяжёлые» конструкции (лист +
# размеры), потом одиночные «N см», «N м», «N шт».
_PAPER_SUFFIX_PATTERNS = [
    # «(0,7*1 м)», «(100 см)», «(70х100см)», «(1 лист)»
    re.compile(r"\s*\(\s*\d[\d,.\s*×xх]*\s*(?:м|см|мм|лист\w*)?\s*\)\s*$", re.IGNORECASE),
    # «лист 1шт 100х70см» / «лист 1 100x70см» (слово «лист» первое, число после)
    re.compile(r"\s+лист\s+\d.*$", re.IGNORECASE),
    # «, 1 лист (0,7*1 м)» / «, 1 лист 100х70см» / «, 1 лист»
    re.compile(
        r"\s*,?\s*\d+\s*(?:листа?|лист|л)\b"
        r"\s*(?:\([^)]*\)|[\d,.\s*×xх]*\s*(?:см|мм|м)?)?\s*$",
        re.IGNORECASE,
    ),
    # «, 70×100 см» / «, 100х70 см»
    re.compile(r"\s*,\s*[\d,.\s×xх*]+\s*(?:см|мм)\s*$", re.IGNORECASE),
    # «, 1 м», «, 1 м.», «, 1м»
    re.compile(r"\s*,\s*\d[\d,.]*\s*м\.?\s*$", re.IGNORECASE),
    # «, 1 шт», «, 1 шт.»
    re.compile(r"\s*,\s*\d+\s*шт\.?\s*$", re.IGNORECASE),
    # висячий запятая+число: «, 0,7»
    re.compile(r"\s*,\s*\d[\d,.]*\s*$"),
]

# Префиксы лент. Варианты из каталога:
#   «Лента репс. 25мм, синий» → «Синий»
#   «Лента атлас. 25мм, красный» → «Красный»
#   «Лента метр (Атлас)» → «Атлас»
#   «Лента хлопковая 2,5 см» → «Хлопковая 2,5 см»
# Идея: сначала срезаем типовой паттерн «Лента <тип> <размер>мм[,]», потом
# общий префикс «Лента [метр]».
_RIBBON_TYPE_SIZE_RE = re.compile(
    r"^\s*лента\s+\S+[.\s]+\d+\s*мм\s*,?\s*",
    re.IGNORECASE,
)
_RIBBON_PREFIX_RE = re.compile(
    r"^\s*лента(?:\s+метр)?\s*[,\-–—]?\s*",
    re.IGNORECASE,
)

# Если после очистки осталась строка в форме «(Что-то)» — снимаем внешние скобки.
_OUTER_PARENS_RE = re.compile(r"^\s*\(\s*(.+?)\s*\)\s*$")


def _strip_outer_parens(text: str) -> str:
    m = _OUTER_PARENS_RE.match(text)
    return m.group(1) if m else text


def _capitalize_first(text: str) -> str:
    """«бархат с люрексом» → «Бархат с люрексом». Не трогает уже написанное с большой."""
    if not text:
        return text
    if text[0].isupper():
        return text
    return text[0].upper() + text[1:]


def _clean_paper(name: str) -> str:
    s = name.strip()
    s = _PAPER_PREFIX_RE.sub("", s)
    # Повторно гоняем суффиксы — их может быть несколько склеено через запятую.
    for _ in range(3):
        before = s
        for pat in _PAPER_SUFFIX_PATTERNS:
            s = pat.sub("", s)
        s = s.strip().rstrip(",").strip()
        if s == before:
            break
    s = _strip_outer_parens(s)
    return s.strip() or name.strip()


def _clean_ribbon(name: str) -> str:
    s = name.strip()
    # 1) «Лента репс. 25мм, синий» → «синий»
    new = _RIBBON_TYPE_SIZE_RE.sub("", s)
    if new != s:
        s = new
    else:
        # 2) общий префикс «Лента метр» / «Лента »
        s = _RIBBON_PREFIX_RE.sub("", s)
    s = _strip_outer_parens(s)
    s = s.strip(" ,-–—")
    s = _capitalize_first(s)
    return s or name.strip()


# --- Коробки ---
# Известные префиксы (срезаем с начала строки целиком, включая название типа).
_BOX_PREFIX_RE = re.compile(
    r"^(?:"
    r"короб\s+с\s+крышкой\s+плотный\s+подарочн\w*|"
    r"коробка\s+крышка[- ]?дно|"
    r"короб\s+с\s+крыш\w*|"
    r"коробка\s+крафт\s+с\s+крышкой|"
    r"короб\s+крафт|"
    r"коробка\s+подарочн\w*|"
    r"короб\s+подарочн\w*|"
    r"коробка|"
    r"короб"
    r")\b\s*",
    re.IGNORECASE,
)
# Известные суффиксы (в конце строки).
_BOX_SUFFIX_RE = re.compile(
    r"\s+(?:коробка\s+подарочн\w*(?:\s+крышка[- ]?дно)?|крышка[- ]?дно|"
    r"коробка\s+крышка[- ]?дно)\s*$",
    re.IGNORECASE,
)
# Размеры в свободной форме «45*35*16,5см», «20х20х20 см»
_BOX_SIZE_RE = re.compile(
    r"\s*\d+[\d,.]*\s*[*×xх]\s*\d+[\d,.\s*×xх]*(?:\s*см|\s*мм)?",
    re.IGNORECASE,
)
# «Куб 20», «Cube 16» — служебный указатель типа+размера в середине имени
_BOX_TYPE_SIZE_RE = re.compile(
    r"\b(?:куб|cube)\s+\d+\b",
    re.IGNORECASE,
)
_BOX_PARENS_RE = re.compile(r"\s*\([^)]*\)")


def _clean_box(name: str) -> str:
    s = name
    # 1. Скобки (обычно там размеры/описание)
    s = _BOX_PARENS_RE.sub(" ", s)
    # 2. Размерные паттерны вне скобок
    s = _BOX_SIZE_RE.sub(" ", s)
    # 3. Тип+размер посередине («Куб 20», «Cube 16»)
    s = _BOX_TYPE_SIZE_RE.sub(" ", s)
    # 4. Известные суффиксы
    for _ in range(3):
        new = _BOX_SUFFIX_RE.sub("", s)
        if new == s:
            break
        s = new
    # 5. Известные префиксы
    s = _BOX_PREFIX_RE.sub("", s)
    # 6. Схлопнуть пробелы, чистый край
    s = re.sub(r"\s+", " ", s).strip(" ,-–—")
    return s or name.strip()


def clean_product_name(name: str | None, product_type: str) -> str:
    """
    Убирает технический префикс/суффикс из названия товара — «человеческое»
    имя для показа пользователю. Возвращает исходную строку, если правило
    для product_type не определено или результат оказался пустым.

    product_type:
      "paper"  — бумага
      "ribbon" — лента
      "box"    — коробка
      иначе    — без изменений
    """
    if not name:
        return ""
    if product_type == "paper":
        return _clean_paper(name)
    if product_type == "ribbon":
        return _clean_ribbon(name)
    if product_type == "box":
        return _clean_box(name)
    return name.strip()
