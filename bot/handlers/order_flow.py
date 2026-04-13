"""FSM-сценарий сбора заказа — полный диалог от описания подарка до подтверждения."""

import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone

from aiogram import Bot, Router, F
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.keyboards.reply import (
    get_box_design_button,
    get_confirmation_keyboard,
    get_design_choice_prompt_keyboard,
    get_extra_notes_keyboard,
    get_free_chat_keyboard,
    get_occasion_keyboard,
    get_operator_keyboard,
    get_packaging_type_keyboard_regular,
    get_packaging_type_keyboard_irregular,
    get_price_result_keyboard,
    get_quantity_keyboard,
    get_recipient_keyboard,
    get_start_keyboard,
    get_warehouse_keyboard,
    get_wishes_prompt_keyboard,
)
from bot.states.order import OrderStates
from bot.utils.gpt import classify_gift_shape
from bot.utils.moysklad import moysklad_client, STOCK_UNKNOWN
from bot.utils.pricing import (
    find_box_type_and_size,
    find_wrap_price,
    format_price,
    get_box_designs_for_size,
    get_box_design_by_id,
    get_box_type_display,
    get_unit_price,
    get_wrap_prices_from_size,
    parse_dimensions,
)
from db.models import MessageLog, MessageRole, Order, OrderStatus, PackagingType

logger = logging.getLogger(__name__)

router = Router(name="order_flow")

# --- Маппинги для callback_data ---

RECIPIENT_MAP = {
    "recipient_female": ("female", "Девушка / Женщина"),
    "recipient_male": ("male", "Мужчина"),
    "recipient_girl": ("girl", "Девочка"),
    "recipient_boy": ("boy", "Мальчик"),
}

OCCASION_MAP = {
    "occasion_wedding": ("Свадьба", "💍 Свадьба"),
    "occasion_newyear": ("Новый год", "🎄 Новый год"),
    "occasion_corporate": ("Корпоратив", "🏢 Корпоратив"),
    "occasion_birthday": ("День рождения", "🎂 День рождения"),
    "occasion_valentine": ("Валентинов день", "💝 Валентинов день"),
    "occasion_baby": ("Рождение ребёнка", "👶 Рождение ребёнка"),
    "occasion_graduation": ("Выпускной", "🎓 Выпускной"),
}

PACKAGING_OPTION_DISPLAY = {
    "wrap_only": "Бумага + лента",
    "box_only": "Коробка",
    "box_and_wrap": "Коробка + бумага + лента",
}

# --- Данные лент и бумаги ---

RIBBONS = {
    "shokoladnii": {"name": "Шоколадная", "url": "https://optim.tildacdn.com/stor6530-3732-4563-b132-363832336237/-/format/webp/85280025.png.webp"},
    "belii": {"name": "Белая", "url": "https://optim.tildacdn.com/stor3738-3039-4164-b164-363838613065/-/format/webp/62825712.png.webp"},
    "chernii": {"name": "Чёрная", "url": "https://optim.tildacdn.com/stor3561-6636-4363-a638-363464643662/-/format/webp/96457049.png.webp"},
    "krasnii": {"name": "Красная", "url": "https://optim.tildacdn.com/stor3534-3331-4465-b166-313230383937/-/format/webp/80599481.png.webp"},
}

PAPERS = {
    "gentle_blue_ribbons": {"name": "Gentle Blue Ribbons", "gender": "male", "url": "https://optim.tildacdn.com/stor3836-6139-4437-a332-633638343936/-/format/webp/16526233.jpg.webp"},
    "confetti": {"name": "Confetti", "gender": "child", "url": "https://optim.tildacdn.com/stor3131-3732-4633-b030-613431396430/-/format/webp/42247842.jpg.webp"},
    "pinki_stars": {"name": "Pinki Stars", "gender": "female", "url": "https://optim.tildacdn.com/stor3161-3561-4634-a165-346432363733/-/format/webp/55988942.jpg.webp"},
    "glamping": {"name": "Glamping", "gender": "child", "url": "https://optim.tildacdn.com/stor6666-3239-4562-a630-326461323335/-/format/webp/51257516.jpg.webp"},
    "blossom_blue": {"name": "Blossom Blue", "gender": "female", "url": "https://optim.tildacdn.com/stor3036-3262-4232-b836-663966383433/-/format/webp/11668449.jpg.webp"},
    "outdoor_soul_escape": {"name": "Outdoor Soul Escape", "gender": "male", "url": "https://optim.tildacdn.com/stor3162-6334-4838-a134-336336623061/-/format/webp/39076272.jpg.webp"},
}

# Маппинг recipient_gender → допустимые gender бумаги
PAPER_GENDER_MAP = {
    "female": {"female"},
    "male": {"male"},
    "girl": {"child"},
    "boy": {"child"},
}

RIBBON_DISPLAY = {k: v["name"] for k, v in RIBBONS.items()}
PAPER_DISPLAY = {k: v["name"] for k, v in PAPERS.items()}

# Ключевые слова техники для умного распознавания
TECH_KEYWORDS = {
    "телефон", "смартфон", "айфон", "iphone", "samsung", "самсунг",
    "фотоаппарат", "камера", "ноутбук", "планшет", "ipad", "айпад",
    "наушники", "колонка", "часы", "приставка", "консоль", "плейстейшн",
    "playstation", "xbox", "nintendo", "макбук", "macbook", "ноут",
    "полароид", "polaroid", "gopro", "гоупро", "дрон", "квадрокоптер",
}


def _extract_dimensions_from_text(text: str) -> tuple[str, tuple[float, float, float] | None]:
    """
    Пытается извлечь размеры из текста с названием подарка.
    Возвращает (название_без_размеров, (l, w, h)) или (исходный_текст, None).
    """
    pattern = r'(\d+[.,]?\d*)\s*[xхХ×*\s,]+\s*(\d+[.,]?\d*)\s*[xхХ×*\s,]+\s*(\d+[.,]?\d*)'
    match = re.search(pattern, text)
    if match:
        try:
            dims = tuple(float(v.replace(",", ".")) for v in match.groups())
            if all(0 < d <= 200 for d in dims):
                name = text[:match.start()].strip().rstrip("-—–")
                if not name:
                    name = text
                return name.strip(), dims
        except ValueError:
            pass
    return text, None


def _is_tech_item(text: str) -> bool:
    """Проверяет, является ли подарок техникой."""
    words = set(text.lower().split())
    return bool(words & TECH_KEYWORDS)


# ============================================================
# Шаг 1 — Название подарка
# ============================================================

@router.message(OrderStates.entering_gift_name)
async def on_gift_name(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    """Получено название подарка → умное распознавание размеров и формы."""
    raw_text = (message.text or "").strip()
    if not raw_text:
        await message.answer("Пожалуйста, опишите ваш подарок текстом.")
        return

    await _log_message(session, message.from_user.id, MessageRole.USER, raw_text)

    # Пытаемся извлечь размеры из текста
    gift_name, extracted_dims = _extract_dimensions_from_text(raw_text)

    if extracted_dims:
        # Размеры найдены в тексте — предзаполняем и пропускаем шаг dimensions
        l, w, h = extracted_dims
        await message.answer("Анализирую ваш подарок...")
        shape = await classify_gift_shape(gift_name)
        await _log_message(
            session, message.from_user.id, MessageRole.ASSISTANT,
            f"Классификация: {gift_name} → {shape}, размеры из текста: {l}×{w}×{h}",
        )
        await state.update_data(
            gift_name=gift_name, gift_shape=shape,
            dimensions=(l, w, h),
        )
        await _show_packaging_recommendation(message, gift_name, shape, state)
        return

    # Проверяем — это техника?
    if _is_tech_item(raw_text):
        await state.update_data(gift_name=gift_name)
        await state.set_state(OrderStates.asking_tech_box)
        await message.answer(
            f"📦 Техника обычно продаётся в прямоугольной коробке.\n"
            f"Ваш {gift_name} уже в коробке или без неё?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="📦 В коробке", callback_data="tech_in_box"),
                    InlineKeyboardButton(text="🔓 Без коробки", callback_data="tech_no_box"),
                ],
            ]),
        )
        return

    # Обычный подарок → GPT-классификация
    await message.answer("Анализирую ваш подарок...")
    shape = await classify_gift_shape(gift_name)
    await _log_message(
        session, message.from_user.id, MessageRole.ASSISTANT,
        f"Классификация подарка: {gift_name} → {shape}",
    )
    await state.update_data(gift_name=gift_name, gift_shape=shape)
    await _show_packaging_recommendation(message, gift_name, shape, state)


async def _show_packaging_recommendation(
    message: Message, gift_name: str, shape: str, state: FSMContext
) -> None:
    """Показывает рекомендацию типа упаковки по форме подарка."""
    if shape == "regular":
        await message.answer(
            f"🎁 Отлично! {gift_name} — подарок правильной формы.\n\n"
            "Рекомендуем упаковку в <b>бумагу + ленту</b> — "
            "это самый красивый и выгодный вариант 🎀\n\n"
            "Выберите способ упаковки:",
            parse_mode="HTML",
            reply_markup=get_packaging_type_keyboard_regular(),
        )
    else:
        await message.answer(
            f"🎁 {gift_name} — нестандартная форма.\n\n"
            "Для нестандартных форм упаковка в бумагу может выглядеть "
            "менее аккуратно — мы рекомендуем коробку, но выбор за вами 😊\n\n"
            "Выберите способ упаковки:",
            parse_mode="HTML",
            reply_markup=get_packaging_type_keyboard_irregular(),
        )
    await state.set_state(OrderStates.choosing_packaging_type)


# ============================================================
# Шаг 1.5 — Техника: в коробке или без?
# ============================================================

@router.callback_query(OrderStates.asking_tech_box, F.data == "tech_in_box")
async def on_tech_in_box(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    """Техника в коробке → regular."""
    await callback.answer()
    data = await state.get_data()
    gift_name = data["gift_name"]
    await _log_message(
        session, callback.from_user.id, MessageRole.ASSISTANT,
        f"Техника в коробке: {gift_name} → regular",
    )
    await state.update_data(gift_shape="regular")
    await _show_packaging_recommendation(callback.message, gift_name, "regular", state)


@router.callback_query(OrderStates.asking_tech_box, F.data == "tech_no_box")
async def on_tech_no_box(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    """Техника без коробки → irregular."""
    await callback.answer()
    data = await state.get_data()
    gift_name = data["gift_name"]
    await _log_message(
        session, callback.from_user.id, MessageRole.ASSISTANT,
        f"Техника без коробки: {gift_name} → irregular",
    )
    await state.update_data(gift_shape="irregular")
    await _show_packaging_recommendation(callback.message, gift_name, "irregular", state)


# ============================================================
# Шаг 2 — Тип упаковки
# ============================================================

@router.callback_query(
    OrderStates.choosing_packaging_type,
    F.data.in_({"packaging_wrap_only", "packaging_box_only", "packaging_box_and_wrap"}),
)
async def on_packaging_choice(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбран тип упаковки → размеры или сразу количество (если размеры уже есть)."""
    await callback.answer()
    option = callback.data.replace("packaging_", "")
    await _collapse_buttons(callback, f"📦 Тип упаковки: {PACKAGING_OPTION_DISPLAY.get(option, option)}")
    await state.update_data(packaging_option=option)

    data = await state.get_data()
    if data.get("dimensions"):
        # Размеры уже извлечены из текста на шаге 1
        dims = data["dimensions"]
        await callback.message.answer(
            f"✅ Зафиксированы размеры: {dims[0]}×{dims[1]}×{dims[2]} см\n\n"
            "Сколько подарков упаковать?",
            reply_markup=get_quantity_keyboard(),
        )
        await state.set_state(OrderStates.entering_quantity)
    else:
        await state.set_state(OrderStates.entering_dimensions)
        await callback.message.answer(
            "Введите три размера подарка в сантиметрах — длину, ширину и высоту.\n"
            "💡 Если подарок составной — измерьте все предметы, сложенные вместе.\n\n"
            "Пример: <code>30 20 15</code>",
            parse_mode="HTML",
        )


# ============================================================
# Шаг 3 — Размеры подарка
# ============================================================

@router.message(OrderStates.entering_dimensions)
async def on_dimensions(message: Message, state: FSMContext) -> None:
    """Обработка ввода размеров подарка."""
    result = parse_dimensions(message.text or "")
    if result is None:
        await message.answer(
            "❌ Не удалось распознать размеры. Пожалуйста, введите три числа — "
            "длину, ширину и высоту в сантиметрах.\n\n"
            "Пример: <code>30 20 15</code> или <code>30x20x15</code>",
            parse_mode="HTML",
        )
        return

    length, width, height = result
    await state.update_data(dimensions=(length, width, height))
    await state.set_state(OrderStates.entering_quantity)
    await message.answer(
        f"✅ Размеры подарка: {length}×{width}×{height} см\n\n"
        "Сколько подарков упаковать?",
        reply_markup=get_quantity_keyboard(),
    )


# ============================================================
# Шаг 3 (продолжение) — Количество
# ============================================================

@router.callback_query(OrderStates.entering_quantity, F.data == "quantity_1")
async def on_quantity_one(
    callback: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Быстрый выбор: 1 подарок."""
    await callback.answer()
    await state.update_data(quantity=1)
    await _process_after_quantity(callback.message, state, bot, session)


@router.message(OrderStates.entering_quantity)
async def on_quantity_text(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Обработка текстового ввода количества."""
    text = (message.text or "").strip()
    try:
        quantity = int(text)
    except ValueError:
        await message.answer("❌ Пожалуйста, введите число (например: 5)")
        return
    if quantity <= 0:
        await message.answer("❌ Количество должно быть больше нуля.")
        return
    if quantity > 10000:
        await message.answer("❌ Для заказов свыше 10 000 шт свяжитесь с оператором.")
        return

    await state.update_data(quantity=quantity)
    await _process_after_quantity(message, state, bot, session)


# ============================================================
# Шаг 4 — РАЗВИЛКА ПО ТИПУ УПАКОВКИ
# ============================================================

async def _process_after_quantity(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Маршрутизация после ввода количества."""
    data = await state.get_data()
    option = data["packaging_option"]

    if option == "wrap_only":
        await _handle_wrap_only(message, state, bot)
    elif option in ("box_only", "box_and_wrap"):
        await _handle_box_selection(message, state, bot)


# ============================================================
# ВЕТКА А: Бумага + лента (без коробки)
# ============================================================

async def _handle_wrap_only(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    """Подбор упаковки бумага+лента по размерной формуле."""
    data = await state.get_data()
    dims = data["dimensions"]
    quantity = data["quantity"]

    box_info = find_box_type_and_size(*dims)
    wrap_type = box_info["type"]
    required_size = box_info["size"]

    if required_size > 200:
        await message.answer(
            "К сожалению, для подарка такого размера стандартная упаковка не подходит. "
            "Наш специалист свяжется с вами! 📞"
        )
        await _notify_operator_custom(bot, message.from_user, dims, quantity, "бумага+лента")
        await state.set_state(OrderStates.free_chat)
        return

    wrap_entry = find_wrap_price(wrap_type, required_size)
    if wrap_entry is None:
        await message.answer(
            "К сожалению, не удалось подобрать упаковку. "
            "Наш специалист свяжется с вами! 📞"
        )
        await _notify_operator_custom(bot, message.from_user, dims, quantity, "бумага+лента")
        await state.set_state(OrderStates.free_chat)
        return

    stock = await moysklad_client.check_stock(wrap_entry["code"])
    stock_text = ""

    if stock == STOCK_UNKNOWN:
        stock_text = "⚠️ Наличие уточните у оператора"
    elif stock >= quantity:
        stock_text = "✅ Упаковка есть в наличии"
    else:
        bigger = get_wrap_prices_from_size(wrap_type, wrap_entry["size"] + 1)
        found = False
        for entry in bigger:
            s = await moysklad_client.check_stock(entry["code"])
            if s >= quantity:
                wrap_entry = entry
                stock_text = (
                    "✅ Упаковка есть в наличии\n"
                    f"(подобран ближайший доступный размер: {entry['size']})"
                )
                found = True
                break
        if not found:
            stock_text = "⚠️ Наличие уточните у оператора"

    wrap_prices = await moysklad_client.get_prices(wrap_entry["code"])
    unit_price = await moysklad_client.get_price_for_quantity(wrap_entry["code"], quantity)
    total_price = unit_price * quantity

    await state.update_data(
        wrap_type=wrap_type,
        wrap_code=wrap_entry["code"],
        wrap_size=wrap_entry["size"],
        wrap_retail=wrap_prices["retail"],
        wrap_from_30=wrap_prices["from_30"],
        wrap_from_100=wrap_prices["from_100"],
        wrap_unit_price=unit_price,
        wrap_total_price=total_price,
        total_price=total_price,
    )

    type_display = get_box_type_display(wrap_type)
    await state.set_state(OrderStates.showing_price)
    await message.answer(
        f"🎀 <b>Упаковка подобрана!</b>\n"
        f"Тип: {type_display} {wrap_entry['size']}\n\n"
        f"💰 <b>Стоимость:</b> {format_price(unit_price)} ₽/шт\n"
        f"<b>Ваш заказ ({quantity} шт): {format_price(total_price)} ₽</b>\n\n"
        f"{stock_text}",
        parse_mode="HTML",
        reply_markup=get_price_result_keyboard(),
    )


# ============================================================
# ВЕТКА Б: Коробка / Коробка + бумага + лента
# ============================================================

async def _handle_box_selection(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    """Подбор коробки: определение размера и показ дизайнов."""
    data = await state.get_data()
    dims = data["dimensions"]
    quantity = data["quantity"]

    box_info = find_box_type_and_size(*dims)
    box_type = box_info["type"]
    required_size = box_info["size"]

    if required_size > 200:
        await message.answer(
            "К сожалению, для подарка такого размера стандартные коробки не подходят. "
            "Наш специалист свяжется с вами! 📞"
        )
        await _notify_operator_custom(bot, message.from_user, dims, quantity, "коробка")
        await state.set_state(OrderStates.free_chat)
        return

    await state.update_data(box_type=box_type, box_size=required_size)

    designs = get_box_designs_for_size(box_type, required_size)
    if not designs:
        await message.answer(
            "К сожалению, коробок подходящего размера нет в каталоге. "
            "Наш специалист свяжется с вами! 📞"
        )
        await _notify_operator_custom(bot, message.from_user, dims, quantity, "коробка")
        await state.set_state(OrderStates.free_chat)
        return

    codes = [d["id"] for d in designs]
    stocks = await moysklad_client.check_stock_by_warehouse_multiple(codes)

    available_designs = []
    for d in designs:
        stock_info = stocks.get(d["id"], {"total": STOCK_UNKNOWN, "warehouses": {}})
        total_stock = stock_info["total"]
        if total_stock == STOCK_UNKNOWN or total_stock < quantity:
            continue
        wh = stock_info["warehouses"]
        stock_t = 0
        stock_p = 0
        for wh_name, wh_stock in wh.items():
            name_lower = wh_name.lower()
            if "таган" in name_lower:
                stock_t += wh_stock
            elif "плющ" in name_lower:
                stock_p += wh_stock
        available_designs.append((d, stock_t, stock_p, stock_info))

    if not available_designs:
        await message.answer(
            f"К сожалению, коробок размера {required_size} нет в достаточном количестве "
            f"(нужно {quantity} шт). Наш специалист свяжется с вами! 📞"
        )
        await _notify_operator_custom(bot, message.from_user, dims, quantity, "коробка")
        await state.set_state(OrderStates.free_chat)
        return

    design_codes = [d["id"] for d in designs]
    all_prices = await moysklad_client.get_prices_multiple(design_codes)

    # Медиагруппа с фото коробок — caption с полным списком у первого фото
    media = []
    desc_lines = ["📦 <b>Доступные дизайны:</b>\n"]
    for i, (design, stock_t, stock_p, stock_info) in enumerate(available_designs, 1):
        prices = all_prices.get(design["id"], {"retail": 0, "from_30": 0, "from_100": 0})
        if quantity >= 100:
            unit_price = prices["from_100"]
        elif quantity >= 30:
            unit_price = prices["from_30"]
        else:
            unit_price = prices["retail"]
        d_name = design["design"].replace("_", " ").title()
        dims_str = f"{design['length']}×{design['width']}×{design['height']} см"
        desc_lines.append(f"{i}. {d_name} — {dims_str} — {format_price(unit_price)} ₽/шт")
        image_url = design.get("image_url", "")
        if image_url:
            media.append(InputMediaPhoto(media=image_url))

    if media:
        media[0] = InputMediaPhoto(
            media=media[0].media,
            caption="\n".join(desc_lines),
            parse_mode="HTML",
        )
        try:
            await bot.send_media_group(chat_id=message.chat.id, media=media)
        except Exception as e:
            logger.warning("Не удалось отправить медиагруппу коробок: %s", e)

    # Кнопки выбора
    rows = []
    for i, (design, *_rest) in enumerate(available_designs, 1):
        d_name = design["design"].replace("_", " ").title()
        rows.append([InlineKeyboardButton(
            text=f"{i}. {d_name}",
            callback_data=f"design_{design['id']}",
        )])

    await message.answer(
        "📦 <b>Выберите дизайн коробки:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await state.set_state(OrderStates.choosing_box_design)


# ============================================================
# Шаг 4Б — Выбор дизайна коробки
# ============================================================

@router.callback_query(OrderStates.choosing_box_design, F.data.startswith("design_"))
async def on_design_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Клиент выбрал дизайн коробки."""
    await callback.answer()
    design_id = callback.data.replace("design_", "")
    design = get_box_design_by_id(design_id)

    if design is None:
        await callback.message.answer("Дизайн не найден. Попробуйте выбрать другой.")
        return

    d_name = design["design"].replace("_", " ").title()
    await _collapse_buttons(callback, f"📦 Коробка: {d_name}")

    data = await state.get_data()
    quantity = data["quantity"]

    prices = await moysklad_client.get_prices(design_id)
    unit_price = await moysklad_client.get_price_for_quantity(design_id, quantity)

    stock_info = await moysklad_client.check_stock_by_warehouse(design_id)
    wh = stock_info["warehouses"]

    stock_t = 0
    stock_p = 0
    for wh_name, wh_stock in wh.items():
        name_lower = wh_name.lower()
        if "таган" in name_lower:
            stock_t += wh_stock
        elif "плющ" in name_lower:
            stock_p += wh_stock

    await state.update_data(
        selected_design_id=design_id,
        selected_design_name=design["design"].replace("_", " ").title(),
        box_code=design["id"],
        box_name=design["name"],
        box_length=design["length"],
        box_width=design["width"],
        box_height=design["height"],
        box_retail=prices["retail"],
        box_from_30=prices["from_30"],
        box_from_100=prices["from_100"],
        box_unit_price=unit_price,
        stock_taganka=stock_t,
        stock_plyushchikha=stock_p,
    )

    both_available = stock_t >= quantity and stock_p >= quantity

    if both_available:
        await state.set_state(OrderStates.choosing_warehouse)
        await callback.message.answer(
            f"✅ Дизайн <b>{design['design'].replace('_', ' ').title()}</b> выбран!\n\n"
            f"Эта коробка доступна в двух пунктах выдачи:\n"
            f"📍 Таганка\n"
            f"📍 Плющиха\n\n"
            f"Какой пункт вам удобнее?\n\n"
            f"💬 <i>Детали доставки или самовывоза менеджер уточнит при подтверждении заказа</i>",
            parse_mode="HTML",
            reply_markup=get_warehouse_keyboard(),
        )
    else:
        if stock_t >= quantity:
            warehouse = "taganka"
            wh_name = "Таганке"
        elif stock_p >= quantity:
            warehouse = "plyushchikha"
            wh_name = "Плющихе"
        else:
            warehouse = "any"
            wh_name = None

        await state.update_data(warehouse=warehouse)
        if wh_name:
            await callback.message.answer(
                f"📍 Эта коробка есть только в пункте на {wh_name}",
            )
        await _show_box_price(callback.message, state)


# ============================================================
# Шаг 4Б — Выбор склада
# ============================================================

@router.callback_query(
    OrderStates.choosing_warehouse,
    F.data.in_({"warehouse_taganka", "warehouse_plyushchikha"}),
)
async def on_warehouse_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Клиент выбрал пункт выдачи."""
    await callback.answer()
    warehouse = callback.data.replace("warehouse_", "")
    wh_display = {"taganka": "Таганка", "plyushchikha": "Плющиха"}.get(warehouse, warehouse)
    await _collapse_buttons(callback, f"📍 Пункт выдачи: {wh_display}")
    await state.update_data(warehouse=warehouse)
    await _show_box_price(callback.message, state)


# ============================================================
# Показ цены для коробки (box_only / box_and_wrap)
# ============================================================

async def _show_box_price(message: Message, state: FSMContext) -> None:
    """Показывает итоговую стоимость для выбранной коробки."""
    data = await state.get_data()
    quantity = data["quantity"]
    option = data["packaging_option"]
    design_name = data["selected_design_name"]
    box_unit_price = data["box_unit_price"]
    warehouse = data.get("warehouse", "any")

    warehouse_display = {
        "taganka": "Таганка",
        "plyushchikha": "Плющиха",
        "any": "Любой",
    }.get(warehouse, warehouse)

    total_price = box_unit_price * quantity

    lines = [
        f"📦 <b>Коробка подобрана!</b>",
        f"Дизайн: {design_name}",
        f"Размер: {data['box_length']}×{data['box_width']}×{data['box_height']} см",
        f"📍 Пункт выдачи: {warehouse_display} <i>(доставка обсуждается с менеджером)</i>",
        "",
        f"💰 <b>Коробка:</b> {format_price(box_unit_price)} ₽/шт",
    ]

    if option == "box_and_wrap":
        dims = data["dimensions"]
        box_info = find_box_type_and_size(*dims)
        wrap_type = box_info["type"]
        wrap_entry = find_wrap_price(wrap_type, box_info["size"])

        if wrap_entry:
            wrap_prices = await moysklad_client.get_prices(wrap_entry["code"])
            wrap_unit = await moysklad_client.get_price_for_quantity(wrap_entry["code"], quantity)
            wrap_total = wrap_unit * quantity
            total_price += wrap_total

            await state.update_data(
                wrap_type=wrap_type,
                wrap_code=wrap_entry["code"],
                wrap_size=wrap_entry["size"],
                wrap_retail=wrap_prices["retail"],
                wrap_from_30=wrap_prices["from_30"],
                wrap_from_100=wrap_prices["from_100"],
                wrap_unit_price=wrap_unit,
                wrap_total_price=wrap_total,
            )

            lines.append(
                f"🎀 <b>Упаковка ({get_box_type_display(wrap_type)} {wrap_entry['size']}):</b> "
                f"{format_price(wrap_unit)} ₽/шт"
            )

    await state.update_data(total_price=total_price)

    lines.extend([
        "",
        f"<b>Ваш заказ ({quantity} шт): {format_price(total_price)} ₽</b>",
    ])

    await state.set_state(OrderStates.showing_price)
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_price_result_keyboard(),
    )


# ============================================================
# Шаг 5 — Обработка кнопок после показа цены
# ============================================================

@router.callback_query(F.data == "price_ok")
async def on_price_ok(callback: CallbackQuery, state: FSMContext) -> None:
    """Цена подходит → пожелания (wrap/box+wrap) или сразу саммари (box_only)."""
    await callback.answer()
    await _collapse_buttons(callback, "✅ Цена подходит, продолжаем")
    data = await state.get_data()
    if not data.get("packaging_option"):
        await callback.message.answer("Заказ не найден. Начните заново: /start")
        return

    if data["packaging_option"] == "box_only":
        await state.update_data(
            recipient_gender=None, recipient_display=None,
            occasion=None, occasion_display=None,
            extra_notes=None,
            selected_ribbon=None, selected_paper=None,
        )
        await _show_summary(callback.message, state)
    else:
        await _ask_wishes(callback.message, state)


@router.callback_query(F.data == "price_change_type")
async def on_price_change_type(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбрать другой тип упаковки → возврат к шагу 2."""
    await callback.answer()
    data = await state.get_data()
    shape = data.get("gift_shape", "regular")
    gift_name = data.get("gift_name", "подарок")

    if shape == "regular":
        await callback.message.answer(
            f"Выберите способ упаковки для «{gift_name}»:",
            reply_markup=get_packaging_type_keyboard_regular(),
        )
    else:
        await callback.message.answer(
            f"Выберите способ упаковки для «{gift_name}»:",
            reply_markup=get_packaging_type_keyboard_irregular(),
        )
    await state.set_state(OrderStates.choosing_packaging_type)


@router.callback_query(F.data == "price_retry")
async def on_price_retry(callback: CallbackQuery, state: FSMContext) -> None:
    """Изменить размеры → возврат к шагу 3."""
    await callback.answer()
    await state.set_state(OrderStates.entering_dimensions)
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )


# ============================================================
# Шаг 6 — Дополнительные пожелания (для wrap_only и box_and_wrap)
# ============================================================

async def _ask_wishes(message: Message, state: FSMContext) -> None:
    """Спрашиваем, хочет ли клиент добавить пожелания."""
    await state.set_state(OrderStates.choosing_recipient)
    await message.answer(
        "Хотите добавить пожелания к упаковке? "
        "Это поможет мастеру сделать всё идеально 🎨",
        reply_markup=get_wishes_prompt_keyboard(),
    )


@router.callback_query(OrderStates.choosing_recipient, F.data == "wishes_skip")
async def on_wishes_skip(callback: CallbackQuery, state: FSMContext) -> None:
    """Пропустить пожелания → выбор ленты/бумаги."""
    await callback.answer()
    await _collapse_buttons(callback, "✍️ Пожелания: пропущено")
    await state.update_data(
        recipient_gender=None, recipient_display=None,
        occasion=None, occasion_display=None,
        extra_notes=None,
    )
    await _ask_design_choice(callback.message, state)


@router.callback_query(OrderStates.choosing_recipient, F.data == "wishes_add")
async def on_wishes_add(callback: CallbackQuery, state: FSMContext) -> None:
    """Добавить пожелания → выбор получателя."""
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Дизайн: выбираю сам")
    await callback.message.answer(
        "🎁 <b>Для кого подарок?</b>\n"
        "Это поможет мастеру подобрать подходящий дизайн упаковки",
        parse_mode="HTML",
        reply_markup=get_recipient_keyboard(),
    )


# --- Получатель ---

@router.callback_query(OrderStates.choosing_recipient, F.data.startswith("recipient_"))
async def on_recipient(callback: CallbackQuery, state: FSMContext) -> None:
    """Обработка выбора получателя подарка."""
    await callback.answer()
    choice = callback.data

    if choice == "recipient_skip":
        await state.update_data(recipient_gender=None, recipient_display=None)
        await _collapse_buttons(callback, "🎁 Для кого подарок: пропущено")
    else:
        gender_code, display = RECIPIENT_MAP[choice]
        await state.update_data(recipient_gender=gender_code, recipient_display=display)
        await _collapse_buttons(callback, f"🎁 Для кого подарок: {display}")

    await state.set_state(OrderStates.choosing_occasion)
    await callback.message.answer(
        "🎉 <b>Какой повод?</b>",
        parse_mode="HTML",
        reply_markup=get_occasion_keyboard(),
    )


# --- Повод ---

@router.callback_query(OrderStates.choosing_occasion, F.data.startswith("occasion_"))
async def on_occasion(callback: CallbackQuery, state: FSMContext) -> None:
    """Обработка выбора повода для подарка."""
    await callback.answer()
    choice = callback.data

    if choice == "occasion_skip":
        await state.update_data(occasion=None, occasion_display=None)
        await _collapse_buttons(callback, "🎉 Какой повод: пропущено")
        await _ask_extra_notes(callback.message, state)
    elif choice == "occasion_other":
        await state.update_data(occasion_custom=True)
        await _collapse_buttons(callback, "🎉 Какой повод: другое")
        await callback.message.answer("Введите повод для подарка:")
    else:
        occasion_code, display = OCCASION_MAP[choice]
        await state.update_data(occasion=occasion_code, occasion_display=display)
        await _collapse_buttons(callback, f"🎉 Какой повод: {display}")
        await _ask_extra_notes(callback.message, state)


@router.message(OrderStates.choosing_occasion)
async def on_occasion_custom_text(message: Message, state: FSMContext) -> None:
    """Обработка текстового ввода повода (вариант «Другое»)."""
    data = await state.get_data()
    if data.get("occasion_custom"):
        text = (message.text or "").strip()
        if not text:
            await message.answer("Пожалуйста, введите повод для подарка:")
            return
        await state.update_data(occasion=text, occasion_display=text, occasion_custom=False)
        await _ask_extra_notes(message, state)


async def _ask_extra_notes(message: Message, state: FSMContext) -> None:
    """Спрашиваем дополнительные пожелания."""
    await state.set_state(OrderStates.entering_extra_notes)
    await message.answer(
        "Любые дополнительные пожелания — цвета, стиль, особые детали...",
        reply_markup=get_extra_notes_keyboard(),
    )


@router.callback_query(OrderStates.entering_extra_notes, F.data == "notes_skip")
async def on_notes_skip(callback: CallbackQuery, state: FSMContext) -> None:
    """Нет пожеланий → выбор ленты/бумаги."""
    await callback.answer()
    await _collapse_buttons(callback, "💬 Пожелания: нет")
    await state.update_data(extra_notes=None)
    await _ask_design_choice(callback.message, state)


@router.message(OrderStates.entering_extra_notes)
async def on_notes_text(message: Message, state: FSMContext) -> None:
    """Обработка текстовых пожеланий."""
    text = (message.text or "").strip()
    if not text:
        await message.answer("Введите ваши пожелания или нажмите «Нет пожеланий».")
        return
    await state.update_data(extra_notes=text)
    await _ask_design_choice(message, state)


# ============================================================
# Шаг 6.5 — Выбор ленты и бумаги
# ============================================================

async def _ask_design_choice(message: Message, state: FSMContext) -> None:
    """Спрашиваем, хочет ли клиент выбрать дизайн бумаги и ленты."""
    await state.set_state(OrderStates.choosing_paper)
    await message.answer(
        "🎨 <b>Хотите выбрать дизайн бумаги и ленты?</b>\n"
        "Или доверьте выбор нашему мастеру 😊",
        parse_mode="HTML",
        reply_markup=get_design_choice_prompt_keyboard(),
    )


@router.callback_query(OrderStates.choosing_paper, F.data == "design_trust_master")
async def on_trust_master_paper(callback: CallbackQuery, state: FSMContext) -> None:
    """Доверить выбор мастеру (на этапе бумаги) → итоговое саммари."""
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Бумага и лента: доверяю мастеру")
    await state.update_data(selected_ribbon=None, selected_paper=None)
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_ribbon, F.data == "design_trust_master")
async def on_trust_master_ribbon(callback: CallbackQuery, state: FSMContext) -> None:
    """Доверить выбор мастеру (на этапе ленты) → итоговое саммари."""
    await callback.answer()
    await _collapse_buttons(callback, "🎀 Лента: доверяю мастеру")
    await state.update_data(selected_ribbon=None)
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_paper, F.data == "design_choose")
async def on_choose_design(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Показать варианты бумаги — медиагруппа + кнопки."""
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Дизайн: выбираю сам")
    await _show_papers(callback.message, state, bot, show_all=False)


async def _show_papers(
    message: Message, state: FSMContext, bot: Bot, show_all: bool
) -> None:
    """Показывает варианты бумаги: медиагруппа + инлайн-кнопки."""
    data = await state.get_data()
    recipient = data.get("recipient_gender")

    if show_all or recipient is None:
        papers_to_show = list(PAPERS.items())
    else:
        allowed_genders = PAPER_GENDER_MAP.get(recipient, set())
        papers_to_show = [
            (code, info) for code, info in PAPERS.items()
            if info["gender"] in allowed_genders
        ]

    # Медиагруппа с фото бумаги — caption у первого фото
    media = []
    desc_lines = ["📄 <b>Доступная бумага:</b>\n"]
    for i, (code, info) in enumerate(papers_to_show, 1):
        media.append(InputMediaPhoto(media=info["url"]))
        desc_lines.append(f"{i}. {info['name']}")
    if media:
        media[0] = InputMediaPhoto(
            media=media[0].media,
            caption="\n".join(desc_lines),
            parse_mode="HTML",
        )
        try:
            await bot.send_media_group(chat_id=message.chat.id, media=media)
        except Exception as e:
            logger.warning("Не удалось отправить медиагруппу бумаги: %s", e)

    # Кнопки выбора
    rows = []
    for i in range(0, len(papers_to_show), 2):
        row = []
        for j in range(2):
            idx = i + j
            if idx < len(papers_to_show):
                code, info = papers_to_show[idx]
                row.append(InlineKeyboardButton(
                    text=f"{idx + 1}. {info['name']}",
                    callback_data=f"paper_{code}",
                ))
        rows.append(row)

    if not show_all and recipient is not None:
        rows.append([InlineKeyboardButton(
            text="🎨 Показать все варианты",
            callback_data="paper_show_all",
        )])

    rows.append([InlineKeyboardButton(
        text="⏭ Доверяю мастеру",
        callback_data="design_trust_master",
    )])

    await message.answer(
        "📄 <b>Выберите бумагу:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(OrderStates.choosing_paper, F.data == "paper_show_all")
async def on_paper_show_all(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Показать все варианты бумаги без фильтрации."""
    await callback.answer()
    await _show_papers(callback.message, state, bot, show_all=True)


@router.callback_query(OrderStates.choosing_paper, F.data.startswith("paper_"))
async def on_paper_chosen(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Выбрана бумага → показать ленты."""
    await callback.answer()
    paper_code = callback.data.replace("paper_", "")
    paper_name = PAPER_DISPLAY.get(paper_code, paper_code)
    await _collapse_buttons(callback, f"📄 Бумага: {paper_name}")
    await state.update_data(selected_paper=paper_code, selected_paper_display=paper_name)
    await state.set_state(OrderStates.choosing_ribbon)
    await _show_ribbons(callback.message, state, bot)


async def _show_ribbons(message: Message, state: FSMContext, bot: Bot) -> None:
    """Показывает варианты лент: медиагруппа + инлайн-кнопки."""
    # Медиагруппа с фото лент — caption у первого фото
    media = []
    ribbon_items = list(RIBBONS.items())
    desc_lines = ["🎀 <b>Доступные ленты:</b>\n"]
    for i, (code, info) in enumerate(ribbon_items, 1):
        media.append(InputMediaPhoto(media=info["url"]))
        desc_lines.append(f"{i}. {info['name']}")
    if media:
        media[0] = InputMediaPhoto(
            media=media[0].media,
            caption="\n".join(desc_lines),
            parse_mode="HTML",
        )
        try:
            await bot.send_media_group(chat_id=message.chat.id, media=media)
        except Exception as e:
            logger.warning("Не удалось отправить медиагруппу лент: %s", e)

    # Кнопки выбора
    rows = []
    for i in range(0, len(ribbon_items), 2):
        row = []
        for j in range(2):
            idx = i + j
            if idx < len(ribbon_items):
                code, info = ribbon_items[idx]
                row.append(InlineKeyboardButton(
                    text=f"{idx + 1}. {info['name']}",
                    callback_data=f"ribbon_{code}",
                ))
        rows.append(row)

    rows.append([InlineKeyboardButton(
        text="⏭ Доверяю мастеру",
        callback_data="design_trust_master",
    )])

    await message.answer(
        "🎀 <b>Выберите ленту:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(OrderStates.choosing_ribbon, F.data.startswith("ribbon_"))
async def on_ribbon_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбрана лента → итоговое саммари."""
    await callback.answer()
    ribbon_code = callback.data.replace("ribbon_", "")
    ribbon_name = RIBBON_DISPLAY.get(ribbon_code, ribbon_code)
    await _collapse_buttons(callback, f"🎀 Лента: {ribbon_name}")
    await state.update_data(selected_ribbon=ribbon_code, selected_ribbon_display=ribbon_name)
    await _show_summary(callback.message, state)


# ============================================================
# Шаг 7 — Итоговое саммари
# ============================================================

async def _show_summary(message: Message, state: FSMContext) -> None:
    """Показывает итог заказа: медиагруппа выбранных элементов + текстовое саммари."""
    data = await state.get_data()
    dims = data.get("dimensions", (0, 0, 0))
    quantity = data.get("quantity", 1)
    total_price = data.get("total_price", 0)
    option = data.get("packaging_option", "")
    option_display = PACKAGING_OPTION_DISPLAY.get(option, option)

    # Медиагруппа из выбранных элементов
    media = []
    if option in ("box_only", "box_and_wrap"):
        design_id = data.get("selected_design_id")
        if design_id:
            design = get_box_design_by_id(design_id)
            if design and design.get("image_url"):
                d_name = data.get("selected_design_name", "—")
                box_dims = (
                    f"{data.get('box_length', 0)}×"
                    f"{data.get('box_width', 0)}×{data.get('box_height', 0)} см"
                )
                media.append(InputMediaPhoto(
                    media=design["image_url"],
                    caption=f"Коробка: {d_name} {box_dims}",
                ))

    paper_code = data.get("selected_paper")
    if paper_code and paper_code in PAPERS:
        media.append(InputMediaPhoto(
            media=PAPERS[paper_code]["url"],
            caption=f"Бумага: {PAPERS[paper_code]['name']}",
        ))

    ribbon_code = data.get("selected_ribbon")
    if ribbon_code and ribbon_code in RIBBONS:
        media.append(InputMediaPhoto(
            media=RIBBONS[ribbon_code]["url"],
            caption=f"Лента: {RIBBONS[ribbon_code]['name']}",
        ))

    if media:
        try:
            from aiogram import Bot
            bot = message.bot
            await bot.send_media_group(chat_id=message.chat.id, media=media)
        except Exception as e:
            logger.warning("Не удалось отправить медиагруппу саммари: %s", e)

    # Текстовое саммари
    lines = ["📋 <b>Итог вашего заказа:</b>\n"]
    lines.append(f"🎁 Подарок: {data.get('gift_name', '—')}")
    lines.append(f"🔢 Количество: {quantity} шт")

    lines.append(f"\n📦 <b>Упаковка:</b>")
    lines.append(f"  Тип: {option_display}")

    if option in ("box_only", "box_and_wrap"):
        design_name = data.get("selected_design_name", "—")
        box_dims = (
            f"{data.get('box_length', 0)}×"
            f"{data.get('box_width', 0)}×{data.get('box_height', 0)} см"
        )
        lines.append(f"  Коробка: {design_name} {box_dims}")

    if option != "box_only":
        paper_name = data.get("selected_paper_display")
        if paper_name:
            lines.append(f"  Бумага: {paper_name}")

        ribbon_name = data.get("selected_ribbon_display")
        if ribbon_name:
            lines.append(f"  Лента: {ribbon_name}")

    if option in ("wrap_only", "box_and_wrap"):
        wrap_type = data.get("wrap_type", "flat")
        wrap_size = data.get("wrap_size", "")
        lines.append(f"  {get_box_type_display(wrap_type)} упаковка: {wrap_size}")

    if option in ("box_only", "box_and_wrap"):
        warehouse = data.get("warehouse", "any")
        wh_display = {"taganka": "Таганка", "plyushchikha": "Плющиха", "any": "Любой"}.get(warehouse, warehouse)
        lines.append(f"📍 Пункт выдачи: {wh_display} <i>(доставка обсуждается с менеджером)</i>")

    lines.append(f"\n💰 Стоимость: {format_price(total_price)} ₽")

    # Пожелания (только для wrap/box+wrap)
    if option != "box_only":
        details = []
        recipient = data.get("recipient_display")
        if recipient:
            details.append(f"👤 Получатель: {recipient}")
        occasion = data.get("occasion_display")
        if occasion:
            details.append(f"🎉 Повод: {occasion}")
        extra_notes = data.get("extra_notes")
        if extra_notes:
            details.append(f"💬 Пожелания: {extra_notes}")
        if details:
            lines.append("")
            lines.extend(details)

    lines.append("\n<b>Всё верно?</b>")

    await state.set_state(OrderStates.confirming_order)
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_confirmation_keyboard(),
    )


# ============================================================
# Шаг 8 — Подтверждение и передача оператору
# ============================================================

@router.callback_query(OrderStates.confirming_order, F.data == "confirm_yes")
async def on_confirm_yes(
    callback: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Заказ подтверждён → сохраняем в БД и уведомляем оператора."""
    await callback.answer()
    data = await state.get_data()
    dims = data.get("dimensions", (0, 0, 0))
    option = data.get("packaging_option", "wrap_only")

    if option == "wrap_only":
        pkg_type = PackagingType.PAPER
    else:
        pkg_type = PackagingType.BOX

    order = Order(
        telegram_user_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
        status=OrderStatus.CONFIRMED,
        packaging_type=pkg_type,
        gift_name=data.get("gift_name"),
        gift_shape=data.get("gift_shape"),
        packaging_option=option,
        gift_length_cm=dims[0],
        gift_width_cm=dims[1],
        gift_height_cm=dims[2],
        quantity=data.get("quantity"),
        selected_box_code=data.get("box_code"),
        selected_box_name=data.get("box_name"),
        box_design=data.get("selected_design_name"),
        warehouse=data.get("warehouse"),
        price_retail=data.get("box_retail") or data.get("wrap_retail"),
        price_from_30=data.get("box_from_30") or data.get("wrap_from_30"),
        price_from_100=data.get("box_from_100") or data.get("wrap_from_100"),
        recipient_gender=data.get("recipient_gender"),
        occasion=data.get("occasion"),
        extra_notes=data.get("extra_notes"),
        selected_ribbon=data.get("selected_ribbon"),
        selected_paper=data.get("selected_paper"),
    )
    session.add(order)
    await session.commit()

    await callback.message.answer(
        "Отлично! 🎉 Ваш заказ принят. Наш специалист свяжется с вами "
        "в ближайшее время для уточнения деталей оплаты и доставки/самовывоза.\n\n"
        "Мы работаем с 10:00 до 20:00 ежедневно.",
        reply_markup=get_start_keyboard(),
    )

    await _notify_operator_order(bot, callback.from_user, data, order.id)
    await state.clear()


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_edit")
async def on_confirm_edit(callback: CallbackQuery, state: FSMContext) -> None:
    """Изменить данные → возврат к вводу размеров."""
    await callback.answer()
    await state.set_state(OrderStates.entering_dimensions)
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_restart")
async def on_confirm_restart(callback: CallbackQuery, state: FSMContext) -> None:
    """Начать заново → шаг 1."""
    await callback.answer()
    await state.clear()
    await state.set_state(OrderStates.entering_gift_name)
    await callback.message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )


# ============================================================
# Уведомления оператору
# ============================================================

async def _notify_operator_order(
    bot: Bot, user, data: dict, order_id: uuid.UUID
) -> None:
    """Отправляет уведомление оператору о новом подтверждённом заказе."""
    username = f"@{user.username}" if user.username else f"ID: {user.id}"
    dims = data.get("dimensions", (0, 0, 0))
    quantity = data.get("quantity", 1)
    total_price = data.get("total_price", 0)
    option = data.get("packaging_option", "")
    option_display = PACKAGING_OPTION_DISPLAY.get(option, option)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

    warehouse = data.get("warehouse", "")
    wh_display = {"taganka": "Таганка", "plyushchikha": "Плющиха", "any": "Любой"}.get(warehouse, "—")

    lines = [
        f"🔔 <b>НОВЫЙ ЗАКАЗ</b> #{str(order_id)[:8]}",
        f"👤 Клиент: {username} (ID: {user.id})",
        f"🎁 Подарок: {data.get('gift_name', '—')}",
        f"📦 Упаковка: {option_display}",
    ]

    if option in ("box_only", "box_and_wrap"):
        design_name = data.get("selected_design_name", "—")
        lines.append(
            f"  📦 Коробка {design_name} "
            f"{data.get('box_length', 0)}×{data.get('box_width', 0)}×{data.get('box_height', 0)}: "
            f"{format_price(data.get('box_unit_price', 0))} ₽/шт"
        )

    if option in ("wrap_only", "box_and_wrap"):
        wrap_type = data.get("wrap_type", "flat")
        wrap_size = data.get("wrap_size", "")
        lines.append(
            f"  🎀 Упаковка {get_box_type_display(wrap_type)} {wrap_size}: "
            f"{format_price(data.get('wrap_unit_price', 0))} ₽/шт"
        )

    if option in ("box_only", "box_and_wrap"):
        lines.append(f"📍 Пункт выдачи: {wh_display}")

    lines.extend([
        f"🔢 Количество: {quantity} шт",
        f"💰 Сумма: {format_price(total_price)} ₽",
    ])

    # Пожелания (только для wrap/box+wrap)
    if option != "box_only":
        recipient = data.get("recipient_display")
        if recipient:
            lines.append(f"👤 Получатель: {recipient}")

        occasion = data.get("occasion_display")
        if occasion:
            lines.append(f"🎉 Повод: {occasion}")

        extra_notes = data.get("extra_notes")
        if extra_notes:
            lines.append(f"💬 Пожелания: {extra_notes}")

        ribbon = data.get("selected_ribbon_display")
        if ribbon:
            lines.append(f"🎀 Лента: {ribbon}")

        paper = data.get("selected_paper_display")
        if paper:
            lines.append(f"📄 Бумага: {paper}")

    lines.append(f"🕐 {now} UTC")

    message_text = "\n".join(lines)
    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            message_text,
            parse_mode="HTML",
            reply_markup=get_operator_keyboard(user.id),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора: %s", e)


async def _notify_operator_custom(
    bot: Bot, user, dims: tuple, quantity: int, order_type: str
) -> None:
    """Уведомление оператора о нестандартном заказе."""
    username = f"@{user.username}" if user.username else f"ID: {user.id}"
    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            f"🔔 Нестандартный заказ ({order_type})\n"
            f"👤 Клиент: {username} (ID: {user.id})\n"
            f"📏 Размер подарка: {dims[0]}×{dims[1]}×{dims[2]} см\n"
            f"🔢 Кол-во: {quantity} шт\n"
            f"Стандартные варианты не подошли.",
            reply_markup=get_operator_keyboard(user.id),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора: %s", e)


# ============================================================
# Callback для кнопок из свободного чата и оператора
# ============================================================

@router.callback_query(F.data == "start_order")
async def on_start_order_from_chat(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка «Рассчитать упаковку» из GPT-чата."""
    await callback.answer()
    await state.set_state(OrderStates.entering_gift_name)
    await callback.message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )


@router.callback_query(F.data == "main_menu")
async def on_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка «Главное меню» — сброс и показ главного меню."""
    await callback.answer()
    await state.clear()
    await callback.message.answer(
        "Выберите действие:",
        reply_markup=get_start_keyboard(),
    )


@router.callback_query(F.data.startswith("op_take_"))
async def on_operator_take(callback: CallbackQuery) -> None:
    """Оператор нажал «Взял в работу»."""
    await callback.answer("Вы взяли заказ в работу ✅")
    await callback.message.edit_text(
        callback.message.text + "\n\n✅ Взято в работу: " + (callback.from_user.full_name or "оператор"),
        parse_mode="HTML",
    )


# ============================================================
# Хелперы
# ============================================================

async def _collapse_buttons(callback: CallbackQuery, result_text: str) -> None:
    """Убирает кнопки из сообщения и заменяет текст на результат выбора."""
    try:
        await callback.message.edit_text(result_text, parse_mode="HTML")
    except Exception:
        pass  # Может не удаться для фото-сообщений или уже отредактированных


async def _log_message(
    session: AsyncSession, user_id: int, role: MessageRole, content: str
) -> None:
    """Сохраняет сообщение в лог messages_log."""
    try:
        log_entry = MessageLog(
            telegram_user_id=user_id,
            role=role,
            content=content,
        )
        session.add(log_entry)
        await session.commit()
    except Exception as e:
        logger.error("Ошибка при логировании сообщения: %s", e)
