"""Тесты для модуля расчёта стоимости упаковки."""

import pytest

from bot.utils.pricing import (
    _round_to_nearest_10,
    find_box_type_and_size,
    find_wrap_price,
    format_price,
    get_box_designs_for_size,
    get_box_type_display,
    get_unit_price,
    get_wrap_prices_from_size,
    gift_fits_in_box,
    load_box_designs_from_file,
    parse_dimensions,
    FLAT_WRAP_PRICES,
    CUBE_WRAP_PRICES,
)


# --- Тес��ы округления ---

class TestRoundToNearest10:
    def test_round_down(self):
        assert _round_to_nearest_10(34) == 30

    def test_round_up_from_5(self):
        assert _round_to_nearest_10(35) == 40

    def test_round_up_from_9(self):
        assert _round_to_nearest_10(39) == 40

    def test_exact_multiple(self):
        assert _round_to_nearest_10(70) == 70

    def test_round_25(self):
        assert _round_to_nearest_10(25) == 20

    def test_small_value(self):
        assert _round_to_nearest_10(5) == 0


# --- Тесты определения типа коробки ---

class TestFindBoxTypeAndSize:
    def test_flat_70x50x10(self):
        """Подарок 70×50×10 → плоский 70."""
        result = find_box_type_and_size(70, 50, 10)
        assert result["type"] == "flat"
        assert result["size"] == 70

    def test_cube_30x25x20(self):
        """Подарок 30×25×20 → кубовый 30."""
        result = find_box_type_and_size(30, 25, 20)
        assert result["type"] == "cube"
        assert result["size"] == 30

    def test_flat_34x20x15(self):
        """Подарок 34×20×15 → max=34→30, min=15, 15 <= 30/2=15 → плоский 30."""
        result = find_box_type_and_size(34, 20, 15)
        assert result["type"] == "flat"
        assert result["size"] == 30

    def test_flat_35x20x15(self):
        """Подарок 35×20×15 → max=35→40, min=15, 15 < 40/2=20 → плоский 40."""
        result = find_box_type_and_size(35, 20, 15)
        assert result["type"] == "flat"
        assert result["size"] == 40

    def test_small_gift(self):
        """Очень маленький подарок — минимальный размер 10."""
        result = find_box_type_and_size(5, 3, 2)
        assert result["size"] == 10

    def test_large_flat(self):
        """Большой плоский пода��ок 180×150×30."""
        result = find_box_type_and_size(180, 150, 30)
        assert result["type"] == "flat"
        assert result["size"] == 180

    def test_sides_returned(self):
        """Проверяем что max_side и min_side возвращаются корректно."""
        result = find_box_type_and_size(50, 30, 10)
        assert result["max_side"] == 50
        assert result["min_side"] == 10


# --- Тесты подбора упаковки бумага+лента ---

class TestFindWrapPrice:
    def test_exact_flat_size(self):
        """Точный размер плоской упаковки."""
        result = find_wrap_price("flat", 70)
        assert result is not None
        assert result["size"] == 70
        assert result["code"] == "87390"
        assert result["retail"] == 2290

    def test_exact_cube_size(self):
        """Точный размер кубовой упаковки."""
        result = find_wrap_price("cube", 30)
        assert result is not None
        assert result["size"] == 30
        assert result["code"] == "87470"
        assert result["retail"] == 1890

    def test_size_up(self):
        """Нет точного размера 45 → берём 50."""
        result = find_wrap_price("flat", 45)
        assert result is not None
        assert result["size"] == 50

    def test_too_large(self):
        """Размер > 200 → None."""
        result = find_wrap_price("flat", 210)
        assert result is None

    def test_smallest(self):
        """Самая маленькая упаковка — размер 10."""
        result = find_wrap_price("flat", 10)
        assert result is not None
        assert result["code"] == "87442"
        assert result["retail"] == 570

    def test_largest(self):
        """Самая большая упаковка — размер 200."""
        result = find_wrap_price("flat", 200)
        assert result is not None
        assert result["code"] == "87438"


class TestGetWrapPricesFromSize:
    def test_from_size_50(self):
        """Все плоские от размера 50 и выше."""
        result = get_wrap_prices_from_size("flat", 50)
        assert len(result) > 0
        assert all(e["size"] >= 50 for e in result)

    def test_from_size_200(self):
        """Только размер 200."""
        result = get_wrap_prices_from_size("flat", 200)
        assert len(result) == 1
        assert result[0]["size"] == 200

    def test_above_max(self):
        """Нет упаковок больше 200."""
        result = get_wrap_prices_from_size("flat", 201)
        assert len(result) == 0


# --- Тесты ценообразования ---

class TestGetUnitPrice:
    def test_retail(self):
        item = {"retail": 100, "from_30": 90, "from_100": 80}
        assert get_unit_price(item, 1) == 100
        assert get_unit_price(item, 29) == 100

    def test_from_30(self):
        item = {"retail": 100, "from_30": 90, "from_100": 80}
        assert get_unit_price(item, 30) == 90
        assert get_unit_price(item, 99) == 90

    def test_from_100(self):
        item = {"retail": 100, "from_30": 90, "from_100": 80}
        assert get_unit_price(item, 100) == 80
        assert get_unit_price(item, 500) == 80


# --- Тесты парсинга размеров ---

class TestParseDimensions:
    def test_spaces(self):
        assert parse_dimensions("30 20 15") == (30.0, 20.0, 15.0)

    def test_commas(self):
        assert parse_dimensions("30, 20, 15") == (30.0, 20.0, 15.0)

    def test_x_latin(self):
        assert parse_dimensions("30x20x15") == (30.0, 20.0, 15.0)

    def test_x_cyrillic(self):
        assert parse_dimensions("30х20х15") == (30.0, 20.0, 15.0)

    def test_invalid_count(self):
        assert parse_dimensions("30 20") is None

    def test_negative(self):
        assert parse_dimensions("-5 20 15") is None

    def test_zero(self):
        assert parse_dimensions("0 20 15") is None

    def test_too_large(self):
        assert parse_dimensions("250 20 15") is None

    def test_float_values(self):
        result = parse_dimensions("30.5 20.5 15.5")
        assert result == (30.5, 20.5, 15.5)

    def test_non_numeric(self):
        assert parse_dimensions("abc def ghi") is None


# --- Тесты проверки влезания подарка в коробку ---

class TestGiftFitsInBox:
    def test_25x25x12_not_in_20(self):
        """Подарок 25×25×12 НЕ влезает в коробку 20×20×10."""
        box_20 = {"length": 20, "width": 20, "height": 10}
        assert gift_fits_in_box((25, 25, 12), box_20) is False

    def test_25x25x12_in_30(self):
        """Подарок 25×25×12 влезает в коробку 30×30×15."""
        box_30 = {"length": 30, "width": 30, "height": 15}
        assert gift_fits_in_box((25, 25, 12), box_30) is True

    def test_19x19x9_in_20(self):
        """Подарок 19×19×9 влезает в коробку 20×20×10."""
        box_20 = {"length": 20, "width": 20, "height": 10}
        assert gift_fits_in_box((19, 19, 9), box_20) is True

    def test_20x20x10_in_20_exact(self):
        """Подарок 20×20×10 влезает впритык в 20×20×10."""
        box_20 = {"length": 20, "width": 20, "height": 10}
        assert gift_fits_in_box((20, 20, 10), box_20) is True

    def test_30x15x8_in_30_rotated(self):
        """Подарок 30×15×8 влезает в 30×30×15 (повёрнут)."""
        box_30 = {"length": 30, "width": 30, "height": 15}
        assert gift_fits_in_box((30, 15, 8), box_30) is True

    def test_21x20x10_not_in_20(self):
        """Подарок 21×20×10 НЕ влезает в 20×20×10."""
        box_20 = {"length": 20, "width": 20, "height": 10}
        assert gift_fits_in_box((21, 20, 10), box_20) is False

    def test_21x20x10_in_30(self):
        """Подарок 21×20×10 влезает в 30×30×15."""
        box_30 = {"length": 30, "width": 30, "height": 15}
        assert gift_fits_in_box((21, 20, 10), box_30) is True


# --- Тесты дизайнов коробок ---

class TestBoxDesigns:
    @pytest.fixture(autouse=True)
    def setup(self):
        load_box_designs_from_file()

    def test_cube_designs_for_size_30(self):
        """3 кубовых дизайна для размера 30."""
        designs = get_box_designs_for_size("cube", 30)
        assert len(designs) == 3
        names = {d["design"] for d in designs}
        assert names == {"bronze", "sweet_cherry", "lavender"}

    def test_flat_designs_for_size_50(self):
        """9 плоских дизайнов для размера 50."""
        designs = get_box_designs_for_size("flat", 50)
        assert len(designs) == 9

    def test_no_designs_for_invalid_size(self):
        """Нет дизайнов для несуществующего размера."""
        designs = get_box_designs_for_size("cube", 25)
        assert len(designs) == 0


# --- Тесты форматирования цены ---

class TestFormatPrice:
    def test_simple(self):
        assert format_price(2290) == "2 290"

    def test_large(self):
        assert format_price(11450) == "11 450"

    def test_small(self):
        assert format_price(570) == "570"


# --- Тесты вспомогательных функций ---

class TestBoxTypeDisplay:
    def test_flat(self):
        assert get_box_type_display("flat") == "Плоская"

    def test_cube(self):
        assert get_box_type_display("cube") == "Кубовая"


# --- Тесты таблиц цен ---

class TestWrapPriceTables:
    def test_flat_prices_count(self):
        assert len(FLAT_WRAP_PRICES) == 20

    def test_cube_prices_count(self):
        assert len(CUBE_WRAP_PRICES) == 20

    def test_flat_prices_sorted(self):
        sizes = [e["size"] for e in FLAT_WRAP_PRICES]
        assert sizes == sorted(sizes)

    def test_cube_prices_sorted(self):
        sizes = [e["size"] for e in CUBE_WRAP_PRICES]
        assert sizes == sorted(sizes)

    def test_all_codes_unique_flat(self):
        codes = [e["code"] for e in FLAT_WRAP_PRICES]
        assert len(codes) == len(set(codes))

    def test_all_codes_unique_cube(self):
        codes = [e["code"] for e in CUBE_WRAP_PRICES]
        assert len(codes) == len(set(codes))
