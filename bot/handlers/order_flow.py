"""FSM-сценарий сбора заказа.

Вся справочная информация (коробки, бумага, ленты, услуги упаковки,
остатки, картинки) берётся из API Мой склад в реальном времени —
никакого хардкода в коде и JSON-файлах.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

MSK_TZ = timezone(timedelta(hours=3))

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.constants import MAX_ORDER_QUANTITY
from bot.keyboards.reply import (
    get_confirmation_keyboard,
    get_design_choice_prompt_keyboard,
    get_occasion_keyboard,
    get_operator_keyboard,
    get_packaging_type_keyboard_irregular,
    get_packaging_type_keyboard_regular,
    get_price_result_keyboard,
    get_quantity_keyboard,
    get_recipient_keyboard,
    get_start_keyboard,
    get_warehouse_keyboard,
)
from bot.states.order import OrderStates
from bot.utils.gallery import show_products_gallery
from bot.utils.gpt import analyze_gift
from bot.utils.moysklad import (
    FOLDER_BOXES,
    FOLDER_PAPER_U,
    FOLDER_RIBBONS_SALE,
    STOCK_UNKNOWN,
    moysklad_client,
)
from bot.utils.pricing import (
    MAX_PACK_SIZE,
    calculate_price,
    determine_wrap_type,
    format_price,
    get_box_type_display,
    parse_dimensions,
)
from db.models import MessageLog, MessageRole, Order, OrderStatus, PackagingType

logger = logging.getLogger(__name__)

router = Router(name="order_flow")

# --- Маппинги ---

RECIPIENT_MAP = {
    "recipient_male": ("male", "Мужчине"),
    "recipient_female": ("female", "Девушке"),
    "recipient_child": ("child", "Ребёнку"),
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

TECH_KEYWORDS = {
    "телефон", "смартфон", "айфон", "iphone", "samsung", "самсунг",
    "фотоаппарат", "камера", "ноутбук", "планшет", "ipad", "айпад",
    "наушники", "колонка", "часы", "приставка", "консоль", "плейстейшн",
    "playstation", "xbox", "nintendo", "макбук", "macbook", "ноут",
    "полароид", "polaroid", "gopro", "гоупро", "дрон", "квадрокоптер",
}

GALLERY_MAX_SHOWN = 10
# Минимум вариантов коробок, которые стараемся показать. Если в группе
# оптимального размера меньше — добираем из следующих, бóльших групп.
MIN_BOX_VARIANTS = 3
# Общий таймаут на загрузку картинок одного набора товаров. Картинки весом
# ~2-3 МБ через downloadHref качаются ~1 сек каждая, при параллелизме 5 это
# ~4 сек на 10 лент — но МС иногда тормозит, поэтому 20.
IMAGE_LOAD_TIMEOUT = 20


async def _load_images_partial(products: list[dict]) -> list[dict]:
    """
    Качает картинки в products (мутирует key 'image_bytes') с общим таймаутом
    IMAGE_LOAD_TIMEOUT и возвращает те, что успели загрузиться.

    Важное отличие от прямого `attach_image_bytes` + `wait_for`: при таймауте
    НЕ превращаем результат в «всё или ничего». Успевшие загрузиться товары
    сохраняют свои bytes — и попадают в галерею. Остальные отсеиваются.

    Параллелизм обеспечен внутри клиента МС (asyncio.gather в
    attach_image_bytes + Semaphore(5) в fetch_image_bytes).
    """
    try:
        await asyncio.wait_for(
            moysklad_client.attach_image_bytes(products),
            timeout=IMAGE_LOAD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[images] таймаут %ds при загрузке %d картинок",
            IMAGE_LOAD_TIMEOUT, len(products),
        )
    loaded = [p for p in products if p.get("image_bytes")]
    logger.info(
        "[images] загружено %d/%d картинок",
        len(loaded), len(products),
    )
    return loaded


def _is_tech_item(text: str) -> bool:
    return bool(set(text.lower().split()) & TECH_KEYWORDS)


# ============================================================
# Хелперы
# ============================================================


async def _send_wait(message: Message, text: str) -> Message | None:
    try:
        return await message.answer(text)
    except Exception as e:
        logger.warning("wait-сообщение не отправлено: %s", e)
        return None


async def _remove_wait(wait_msg: Message | None) -> None:
    if wait_msg is None:
        return
    try:
        await wait_msg.delete()
    except Exception:
        pass


@asynccontextmanager
async def _keep_typing(bot: Bot, chat_id: int, action: str = ChatAction.UPLOAD_PHOTO):
    """
    Фоновая задача: повторяет chat_action каждые 4 секунды, чтобы клиент
    видел «бот работает», пока длится долгий запрос. Telegram показывает
    индикатор ~5 сек с момента action — с запасом.
    """
    stop = asyncio.Event()

    async def _loop() -> None:
        try:
            while not stop.is_set():
                try:
                    await bot.send_chat_action(chat_id, action)
                except Exception as e:
                    logger.debug("send_chat_action err: %s", e)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=4)
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def _collapse_buttons(callback: CallbackQuery, result_text: str) -> None:
    try:
        await callback.message.edit_text(result_text, parse_mode="HTML")
    except Exception:
        pass


async def _log_message(
    session: AsyncSession, user_id: int, role: MessageRole, content: str
) -> None:
    try:
        session.add(MessageLog(
            telegram_user_id=user_id,
            role=role,
            content=content,
        ))
        await session.commit()
    except Exception as e:
        logger.error("Ошибка логирования сообщения: %s", e)


def _format_product_id(p: dict) -> str:
    """Человекочитаемый id товара для уведомления оператору."""
    code = (p.get("code") or "").strip()
    article = (p.get("article") or "").strip()
    if article:
        return f"код: {code} | арт: {article}"
    return f"код: {code}" if code else "—"


def _box_size_key(box: dict) -> tuple[int, int, int]:
    """
    Уникальный «отпечаток» габаритов коробки: тройка сторон, отсортированная
    по убыванию. Коробки с одинаковыми тремя сторонами (независимо от того,
    что назвали длиной/шириной/высотой) дают один и тот же ключ — это и есть
    «один размер». (0,0,0) — если размеры неизвестны.
    """
    d = box.get("dimensions") or {}
    try:
        sides = sorted(
            (int(d.get("length") or 0),
             int(d.get("width") or 0),
             int(d.get("height") or 0)),
            reverse=True,
        )
    except (TypeError, ValueError):
        return (0, 0, 0)
    return (sides[0], sides[1], sides[2])


def _box_max_side(box: dict) -> int:
    """Максимальная сторона коробки — используется только для логов."""
    return _box_size_key(box)[0]


def _narrow_to_min_available_size(
    boxes: list[dict],
    quantity: int,
    *,
    min_variants: int = MIN_BOX_VARIANTS,
) -> list[dict]:
    """
    Собирает подходящие коробки начиная с минимальной размерной группы.
    Если в ней меньше `min_variants` дизайнов с остатками — добираем из
    следующих групп по возрастанию, пока не наберём ≥ min_variants.

    Группа = коробки с идентичными тремя сторонами (отсортированными по
    убыванию). Группы сравниваются лексикографически: (40, 30, 5) идёт
    раньше (40, 31, 16) — и гораздо раньше (40, 40, 40). То есть плоская
    коробка выигрывает у куба при одинаковой максимальной стороне.

    Пример для подарка 30×40×5, если в каталоге:
      (40, 30, 5)   — 1 коробка с остатком   ← минимум, но мало
      (40, 30, 10)  — 2 коробки с остатками  ← добираем
      (40, 31, 16)  — 1 коробка с остатком   ← ещё добор до 3+
    Результат: 4 коробки из трёх размерных групп, первая — плоская 40×30×5.

    Внутри группы порядок сохраняем тот, в котором пришли.
    """
    if not boxes:
        return []
    keys = sorted({k for b in boxes if (k := _box_size_key(b)) != (0, 0, 0)})
    collected: list[dict] = []
    for key in keys:
        group = [b for b in boxes if _box_size_key(b) == key]
        available = [
            b for b in group
            if isinstance(b.get("stock"), dict) and b["stock"]["total"] >= quantity
        ]
        if available:
            collected.extend(available)
            if len(collected) >= min_variants:
                break
    return collected


def _sample_for_gallery(
    products: list[dict], max_shown: int, *, show_all: bool
) -> list[dict]:
    """
    Выбирает подмножество товаров для показа, ДО загрузки картинок.
    Случайные — если товаров больше лимита и show_all=False.
    Нестандартные (is_nonstandard) показываем после стандартных.
    """
    standard = [p for p in products if not p.get("is_nonstandard")]
    nonstandard = [p for p in products if p.get("is_nonstandard")]

    if show_all or len(standard) <= max_shown:
        shown_standard = list(standard)
    else:
        shown_standard = random.sample(standard, max_shown)

    # нестандартных показываем сколько есть (но не раздуваем)
    return shown_standard + nonstandard[:max_shown]


def _short_product_summary(p: dict) -> dict:
    """Упакованные данные товара для хранения в FSM-state.

    image_bytes сохраняем прямо в state (MemoryStorage — в памяти процесса,
    лишних 0.5МБ на продукт не мешают). Это нужно, чтобы в саммари заказа
    переотправить картинку без повторного запроса к МС.
    """
    return {
        "id": p["id"],
        "uid": p["uid"],
        "name": p["name"],
        "display_name": p.get("display_name") or p["name"],
        "kind": p.get("kind"),
        "code": p.get("code"),
        "article": p.get("article"),
        "price": p.get("price", 0.0),
        "image_bytes": p.get("image_bytes"),
        "dimensions": p.get("dimensions"),
        "stock": p.get("stock"),
        "is_nonstandard": p.get("is_nonstandard", False),
    }


# ============================================================
# Шаг 1 — Название подарка
# ============================================================


@router.message(OrderStates.entering_gift_name)
async def on_gift_name(
    message: Message, state: FSMContext, session: AsyncSession, bot: Bot
) -> None:
    raw_text = (message.text or "").strip()
    if not raw_text:
        await message.answer("Пожалуйста, опишите ваш подарок текстом.")
        return

    await _log_message(session, message.from_user.id, MessageRole.USER, raw_text)
    # Оригинальный запрос клиента + telegram-профиль — нужны для уведомления
    # оператору даже если дальше идут callback-и (у них from_user может быть
    # корректный, но для надёжности берём тот профиль, с которого начался заказ).
    await state.update_data(
        raw_input=raw_text,
        telegram_user_id=message.from_user.id,
        telegram_username=message.from_user.username,
    )

    wait_msg = await _send_wait(message, "🔍 Анализирую ваш подарок...")
    try:
        analysis = await analyze_gift(raw_text)
    finally:
        await _remove_wait(wait_msg)

    gift_name = analysis.get("gift_name")
    shape = analysis["shape"]
    dims = analysis["dimensions"]
    extracted_qty = analysis.get("quantity")

    # Если GPT не распознал конкретный предмет — переспрашиваем, сохраняя
    # то, что уже удалось извлечь (например quantity из «50 наборов»).
    if shape == "unknown" or not gift_name:
        if extracted_qty:
            await state.update_data(quantity=extracted_qty)
        await message.answer(
            "🎁 Подскажите, что именно будем упаковывать? "
            "Например: книга, блендер, духи, игрушка..."
        )
        return

    # quantity из первого сообщения → прокидываем в state, позже
    # _process_after_quantity подхватит и пропустит шаг выбора количества.
    if extracted_qty:
        await state.update_data(quantity=extracted_qty)

    if dims is None and _is_tech_item(raw_text):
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

    if dims is not None:
        length, width, height = dims
        if max(length, width, height) > MAX_PACK_SIZE:
            await _handle_oversized_gift(message, state, bot, (length, width, height))
            return
        await _log_message(
            session, message.from_user.id, MessageRole.ASSISTANT,
            f"Разбор: {gift_name} → {shape}, размеры: {length}×{width}×{height}",
        )
        await state.update_data(
            gift_name=gift_name, gift_shape=shape,
            dimensions=(length, width, height),
        )
        await _show_packaging_recommendation(message, gift_name, shape, state)
        return

    await _log_message(
        session, message.from_user.id, MessageRole.ASSISTANT,
        f"Разбор подарка: {gift_name} → {shape}",
    )
    await state.update_data(gift_name=gift_name, gift_shape=shape)
    await _show_packaging_recommendation(message, gift_name, shape, state)


async def _show_packaging_recommendation(
    message: Message, gift_name: str, shape: str, state: FSMContext
) -> None:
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
# Шаг 1.5 — Техника в коробке / без
# ============================================================


@router.callback_query(OrderStates.asking_tech_box, F.data == "tech_in_box")
async def on_tech_in_box(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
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
async def on_packaging_choice(
    callback: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession,
) -> None:
    await callback.answer()
    option = callback.data.replace("packaging_", "")
    await _collapse_buttons(
        callback, f"📦 Тип упаковки: {PACKAGING_OPTION_DISPLAY.get(option, option)}"
    )
    await state.update_data(packaging_option=option)

    data = await state.get_data()
    has_dims = bool(data.get("dimensions"))
    has_qty = bool(data.get("quantity"))

    if has_dims and has_qty:
        # И размеры и количество уже известны (например, извлечены GPT-ом или
        # прилетели через callback) — пропускаем оба шага.
        dims = data["dimensions"]
        qty = data["quantity"]
        await callback.message.answer(
            f"✅ Размеры: {dims[0]}×{dims[1]}×{dims[2]} см · Количество: {qty} шт",
        )
        await _process_after_quantity(callback.message, state, bot, session)
        return

    if has_dims:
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
# Шаг 3 — Размеры и количество
# ============================================================


@router.message(OrderStates.entering_dimensions)
async def on_dimensions(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession,
) -> None:
    result = parse_dimensions(message.text or "")
    if result is None:
        await message.answer(
            "❌ Не удалось распознать размеры. Введите три числа через пробел или запятую.\n\n"
            "Пример: <code>30 20 15</code>",
            parse_mode="HTML",
        )
        return

    length, width, height = result
    if max(length, width, height) > MAX_PACK_SIZE:
        await _handle_oversized_gift(message, state, bot, (length, width, height))
        return

    await state.update_data(dimensions=(length, width, height))

    # Если quantity уже известно (например, GPT извлёк из первого сообщения) —
    # пропускаем шаг выбора количества.
    data = await state.get_data()
    if data.get("quantity"):
        await message.answer(
            f"✅ Размеры: {length}×{width}×{height} см · "
            f"Количество: {data['quantity']} шт",
        )
        await _process_after_quantity(message, state, bot, session)
        return

    await state.set_state(OrderStates.entering_quantity)
    await message.answer(
        f"✅ Размеры подарка: {length}×{width}×{height} см\n\n"
        "Сколько подарков упаковать?",
        reply_markup=get_quantity_keyboard(),
    )


async def _handle_oversized_gift(
    message: Message, state: FSMContext, bot: Bot,
    dims: tuple[float, float, float],
) -> None:
    data = await state.get_data()
    gift_name = data.get("gift_name", "—")
    length, width, height = dims

    await message.answer(
        "📏 Размеры вашего подарка превышают 200 см — это нестандартный "
        "крупногабаритный заказ.\n\n"
        "Наш специалист свяжется с вами и подберёт индивидуальное решение! 📞",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Начать заново", callback_data="start_order"),
        ]]),
    )

    user = message.from_user
    username = f"@{user.username}" if user.username else f"ID: {user.id}"
    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            (
                "🔔 <b>НЕСТАНДАРТНЫЙ ГАБАРИТ</b>\n"
                f"Клиент: {username} (ID: {user.id})\n"
                f"Подарок: {gift_name}\n"
                f"Размеры: {length}×{width}×{height} см\n"
                "Требуется индивидуальный расчёт"
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора о нестандартном габарите: %s", e)

    await state.clear()


@router.callback_query(OrderStates.entering_quantity, F.data == "quantity_1")
async def on_quantity_one(
    callback: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🔢 Количество: 1 подарок")
    await state.update_data(quantity=1)
    await _process_after_quantity(callback.message, state, bot, session)


@router.callback_query(OrderStates.entering_quantity, F.data == "quantity_edit_dims")
async def on_quantity_edit_dims(callback: CallbackQuery, state: FSMContext) -> None:
    """Возврат к вводу размеров. Подарок и тип упаковки сохраняются в state."""
    await callback.answer()
    await _collapse_buttons(callback, "✏️ Возвращаемся к вводу размеров")
    # Сбрасываем только dimensions (чтобы _handle_packaging_choice снова запросил их)
    data = await state.get_data()
    data.pop("dimensions", None)
    await state.set_data(data)
    await state.set_state(OrderStates.entering_dimensions)
    await callback.message.answer(
        "Введите новые размеры подарка в сантиметрах — длину, ширину и высоту.\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )


@router.message(OrderStates.entering_quantity)
async def on_quantity_text(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    text = (message.text or "").strip()
    try:
        quantity = int(text)
    except ValueError:
        await message.answer("❌ Пожалуйста, введите число (например: 5)")
        return
    if quantity <= 0:
        await message.answer("❌ Количество должно быть больше нуля. Введите число.")
        return
    if quantity > MAX_ORDER_QUANTITY:
        await _handle_oversized_quantity(message, state, bot, quantity)
        return

    await state.update_data(quantity=quantity)
    await _process_after_quantity(message, state, bot, session)


async def _handle_oversized_quantity(
    message: Message, state: FSMContext, bot: Bot, quantity: int,
) -> None:
    data = await state.get_data()
    gift_name = data.get("gift_name", "—")
    dims = data.get("dimensions", (0, 0, 0))

    max_display = f"{MAX_ORDER_QUANTITY:,}".replace(",", " ")
    await message.answer(
        "📦 Это очень большой корпоративный заказ!\n"
        f"Для заказов свыше {max_display} штук мы подбираем условия индивидуально.\n"
        "Наш специалист свяжется с вами в ближайшее время 📞",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Начать заново", callback_data="start_order"),
        ]]),
    )

    user = message.from_user
    username = f"@{user.username}" if user.username else f"ID: {user.id}"
    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            (
                "🔔 <b>КРУПНЫЙ ЗАКАЗ</b>\n"
                f"Клиент: {username} (ID: {user.id})\n"
                f"Подарок: {gift_name}\n"
                f"Размеры: {dims[0]}×{dims[1]}×{dims[2]} см\n"
                f"Запрошенное количество: {quantity} шт\n"
                "Требуется индивидуальный расчёт"
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора о крупном заказе: %s", e)

    await state.clear()


# ============================================================
# Шаг 4 — Развилка по типу упаковки
# ============================================================


async def _process_after_quantity(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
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
    data = await state.get_data()
    dims = data["dimensions"]
    quantity = data["quantity"]

    wrap_type, required_size = determine_wrap_type(*dims)

    if required_size > MAX_PACK_SIZE:
        await _reject_wrap(message, bot, dims, quantity, state)
        return

    wait_msg = await _send_wait(message, "🔢 Подбираю упаковку и считаю стоимость...")
    try:
        wrap_service = await moysklad_client.find_wrap_service(wrap_type, required_size)
    finally:
        await _remove_wait(wait_msg)

    if wrap_service is None:
        await _reject_wrap(message, bot, dims, quantity, state)
        return

    base_price = wrap_service["price"]
    unit_price = calculate_price(base_price, quantity)
    total_price = unit_price * quantity

    await state.update_data(
        wrap_service=_short_product_summary(wrap_service) | {
            "wrap_type": wrap_service["wrap_type"],
            "size": wrap_service["size"],
        },
        wrap_base_price=base_price,
        wrap_unit_price=unit_price,
        wrap_total_price=total_price,
        total_price=total_price,
    )

    type_display = get_box_type_display(wrap_type)
    await state.set_state(OrderStates.showing_price)
    await message.answer(
        f"🎀 <b>Упаковка подобрана!</b>\n"
        f"Тип: {type_display} {wrap_service['size']}\n\n"
        f"💰 <b>Стоимость:</b> {format_price(unit_price)} ₽/шт\n"
        f"<b>Ваш заказ ({quantity} шт): {format_price(total_price)} ₽</b>",
        parse_mode="HTML",
        reply_markup=get_price_result_keyboard(),
    )


async def _reject_wrap(
    message: Message, bot: Bot,
    dims: tuple, quantity: int, state: FSMContext,
) -> None:
    await message.answer(
        "К сожалению, подходящей упаковки в наличии нет. "
        "Наш специалист свяжется с вами! 📞"
    )
    await _notify_operator_custom(bot, message.from_user, dims, quantity, "бумага+лента")
    await state.set_state(OrderStates.free_chat)


# ============================================================
# ВЕТКА Б: Коробка / Коробка + бумага + лента
# ============================================================


async def _handle_box_selection(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    """
    Для коробок: сначала показываем клиенту найденные подходящие коробки
    до вопросов о получателе/поводе (быстрая обратная связь, что у нас что-то
    есть). После выбора коробки → дальше стандартные пожелания.
    """
    data = await state.get_data()
    dims = data["dimensions"]
    quantity = data["quantity"]

    if max(dims) > MAX_PACK_SIZE:
        await _reject_box(message, bot, dims, quantity, state)
        return

    wait_msg = await _send_wait(message, "📦 Подбираю подходящие коробки...")
    try:
        async with _keep_typing(bot, message.chat.id):
            candidates = await moysklad_client.find_suitable_boxes(
                gift_l=dims[0], gift_w=dims[1], gift_h=dims[2],
                quantity=quantity,
            )
            # Остатки — одним пакетным запросом на всю папку.
            await moysklad_client.attach_stocks(candidates, folder_id=FOLDER_BOXES)

            # Шаг 1: минимальный размер, где есть остатки.
            min_size_group = _narrow_to_min_available_size(candidates, quantity)

            if not min_size_group:
                await _remove_wait(wait_msg)
                await _reject_box(message, bot, dims, quantity, state)
                return

            logger.info(
                "[boxes] Подобрано %d коробок, минимальная группа %s: %d шт",
                len(candidates), _box_size_key(min_size_group[0]), len(min_size_group),
            )

            # Шаг 2: качаем картинки сразу ДЛЯ ВСЕЙ min-группы.
            # В МС поле has_image ненадёжно, а у variant без своей картинки
            # fallback на parent product делается внутри fetch_image_bytes.
            # Загружаем верхний лимит — до 2× max_shown, чтобы точно набрать 10
            # с картинками даже если у половины их нет. Таймаут и partial-
            # результаты — через _load_images_partial.
            pool_with_images = min_size_group[: GALLERY_MAX_SHOWN * 2]
            with_img = await _load_images_partial(pool_with_images)
            without_img = [p for p in pool_with_images if not p.get("image_bytes")]
            logger.info(
                "[boxes] Из пула %d коробок: с картинками %d, без — %d",
                len(pool_with_images), len(with_img), len(without_img),
            )

            # Шаг 4: сэмплируем из имеющих картинки.
            to_show = _sample_for_gallery(
                with_img, GALLERY_MAX_SHOWN, show_all=False,
            )

            # Если вообще ничего с картинками — показываем без фото (текст)
            if not to_show and min_size_group:
                logger.warning(
                    "[boxes] Ни у одной из %d коробок нет картинки — "
                    "показываем текстом",
                    len(pool_with_images),
                )
                to_show = _sample_for_gallery(
                    min_size_group, GALLERY_MAX_SHOWN, show_all=False,
                )

            for i, p in enumerate(to_show, 1):
                logger.info(
                    "[box-preview] %d. %s | id=%s | img=%s",
                    i, p.get("display_name") or p["name"], p["id"],
                    bool(p.get("image_bytes")),
                )
    except Exception:
        await _remove_wait(wait_msg)
        raise

    await _present_box_gallery(message, state, bot, to_show, full_pool=min_size_group)
    await _remove_wait(wait_msg)


async def _present_box_gallery(
    message: Message, state: FSMContext, bot: Bot,
    to_show: list[dict], *, full_pool: list[dict] | None = None,
    show_all: bool = False,
) -> None:
    """
    Показывает галерею уже пре-сэмплированных коробок (`to_show` — ровно то,
    что поедет в медиагруппу). `full_pool` — весь набор минимальной группы,
    нужен для кнопки «Показать все».
    """
    candidates_by_id = {p["id"]: _short_product_summary(p) for p in to_show}
    # Кандидатов для клика храним те, что на экране
    await state.update_data(box_candidates=candidates_by_id)

    data = await state.get_data()
    quantity = data["quantity"]

    # Кнопка «Показать все» появляется только если в пуле минимальной группы
    # больше коробок, чем мы сейчас отрисовали.
    pool = full_pool or to_show
    has_more = len(pool) > len(to_show) and not show_all

    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="📦 <b>Подобрали для вас коробки:</b>",
        button_prefix="box_",
        quantity=quantity,
        max_shown=GALLERY_MAX_SHOWN,
        show_all_button=has_more,
        show_trust_master=False,
        prompt_text="📦 <b>Выберите дизайн коробки:</b>",
    )
    await state.set_state(OrderStates.choosing_box_design)


async def _reject_box(
    message: Message, bot: Bot,
    dims: tuple, quantity: int, state: FSMContext,
) -> None:
    await message.answer(
        "К сожалению, коробок подходящего размера в достаточном количестве "
        "нет в наличии. Наш специалист свяжется с вами! 📞"
    )
    await _notify_operator_custom(bot, message.from_user, dims, quantity, "коробка")
    await state.set_state(OrderStates.free_chat)


# --- Callbacks для галереи коробок ---


@router.callback_query(OrderStates.choosing_box_design, F.data == "box___all__")
async def on_box_show_all(
    callback: CallbackQuery, state: FSMContext, bot: Bot,
) -> None:
    """Показать все коробки МИНИМАЛЬНОГО размера (без сужения до 10 случайных)."""
    await callback.answer()
    data = await state.get_data()
    dims = data["dimensions"]
    quantity = data["quantity"]

    wait_msg = await _send_wait(callback.message, "📦 Подгружаю все варианты...")
    try:
        async with _keep_typing(bot, callback.message.chat.id):
            candidates = await moysklad_client.find_suitable_boxes(
                gift_l=dims[0], gift_w=dims[1], gift_h=dims[2],
                quantity=quantity,
            )
            await moysklad_client.attach_stocks(candidates, folder_id=FOLDER_BOXES)
            min_size_group = _narrow_to_min_available_size(candidates, quantity)

            if not min_size_group:
                await _remove_wait(wait_msg)
                await callback.message.answer(
                    "Других вариантов с нужным количеством в наличии не нашлось."
                )
                return

            # Здесь показываем ВСЮ группу минимального размера (до лимита галереи).
            # Берём с запасом — после фильтрации по успешно загруженным
            # картинкам останется достаточно.
            pool = min_size_group[: GALLERY_MAX_SHOWN * 2]
            loaded = await _load_images_partial(pool)
            to_show = loaded[:GALLERY_MAX_SHOWN] or min_size_group[:GALLERY_MAX_SHOWN]
    except Exception:
        await _remove_wait(wait_msg)
        raise

    await _present_box_gallery(
        callback.message, state, bot, to_show,
        full_pool=min_size_group, show_all=True,
    )
    await _remove_wait(wait_msg)


@router.callback_query(OrderStates.choosing_box_design, F.data.startswith("box_"))
async def on_box_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбрана конкретная коробка."""
    await callback.answer()
    product_id = callback.data[len("box_"):]
    if product_id in ("__all__", "__trust__"):
        return

    data = await state.get_data()
    candidates = data.get("box_candidates") or {}
    chosen = candidates.get(product_id)
    if not chosen:
        await callback.message.answer("Эта коробка уже недоступна. Попробуйте выбрать другую.")
        return

    # Сохраняем как основной product и считаем цену
    quantity = data["quantity"]
    unit_price = calculate_price(chosen["price"], quantity)
    stock_info = chosen.get("stock") or {"Таганка": 0, "Плющиха": 0, "total": 0}

    await state.update_data(
        box_product=chosen,
        box_base_price=chosen["price"],
        box_unit_price=unit_price,
        stock_taganka=stock_info.get("Таганка", 0),
        stock_plyushchikha=stock_info.get("Плющиха", 0),
    )

    display = chosen.get("display_name") or chosen["name"]
    await _collapse_buttons(callback, f"📦 Коробка: {display}")

    # Если коробка есть на обоих складах — спрашиваем, если нет — выбираем за клиента
    t = stock_info.get("Таганка", 0)
    p = stock_info.get("Плющиха", 0)
    both_available = t >= quantity and p >= quantity

    if both_available:
        await state.set_state(OrderStates.choosing_warehouse)
        await callback.message.answer(
            f"✅ Дизайн <b>{display}</b> выбран!\n\n"
            f"Эта коробка доступна в двух пунктах выдачи:\n"
            f"📍 Таганка\n"
            f"📍 Плющиха\n\n"
            f"Какой пункт вам удобнее?\n\n"
            f"💬 <i>Детали доставки или самовывоза менеджер уточнит при подтверждении заказа</i>",
            parse_mode="HTML",
            reply_markup=get_warehouse_keyboard(),
        )
    else:
        if t >= quantity:
            warehouse, wh_name = "taganka", "Таганке"
        elif p >= quantity:
            warehouse, wh_name = "plyushchikha", "Плющихе"
        else:
            warehouse, wh_name = "any", None
        await state.update_data(warehouse=warehouse)
        if wh_name:
            await callback.message.answer(f"📍 Эта коробка есть только в пункте на {wh_name}")
        await _show_box_price(callback.message, state)


@router.callback_query(
    OrderStates.choosing_warehouse,
    F.data.in_({"warehouse_taganka", "warehouse_plyushchikha"}),
)
async def on_warehouse_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    warehouse = callback.data.replace("warehouse_", "")
    wh_display = {"taganka": "Таганка", "plyushchikha": "Плющиха"}.get(warehouse, warehouse)
    await _collapse_buttons(callback, f"📍 Пункт выдачи: {wh_display}")
    await state.update_data(warehouse=warehouse)
    await _show_box_price(callback.message, state)


async def _show_box_price(message: Message, state: FSMContext) -> None:
    """Итоговая стоимость для коробки (+ бумага, если box_and_wrap)."""
    data = await state.get_data()
    quantity = data["quantity"]
    option = data["packaging_option"]
    box_product = data["box_product"]
    box_unit_price = data["box_unit_price"]
    warehouse = data.get("warehouse", "any")

    warehouse_display = {
        "taganka": "Таганка",
        "plyushchikha": "Плющиха",
        "any": "Любой",
    }.get(warehouse, warehouse)

    total_price = box_unit_price * quantity

    box_dims = box_product.get("dimensions") or {}
    if box_dims:
        dims_str = f"{box_dims['length']}×{box_dims['width']}×{box_dims['height']} см"
    else:
        dims_str = "размер уточнит мастер"

    lines = [
        "📦 <b>Коробка подобрана!</b>",
        f"Дизайн: {box_product.get('display_name') or box_product['name']}",
        f"Размер: {dims_str}",
        f"📍 Пункт выдачи: {warehouse_display} <i>(доставка обсуждается с менеджером)</i>",
        "",
        f"💰 <b>Коробка:</b> {format_price(box_unit_price)} ₽/шт",
    ]

    if option == "box_and_wrap":
        # Упаковка бумагой оборачивает КОРОБКУ, а не подарок напрямую —
        # считаем тип/размер упаковки от габаритов выбранной коробки.
        bd = box_product.get("dimensions") or {}
        if bd.get("length") and bd.get("width") and bd.get("height"):
            wrap_type, wrap_size = determine_wrap_type(
                bd["length"], bd["width"], bd["height"]
            )
        else:
            # У коробки нет размеров — fallback на подарок
            wrap_type, wrap_size = determine_wrap_type(*data["dimensions"])
        wait_msg = await _send_wait(message, "🔢 Подбираю упаковку бумагой...")
        try:
            wrap_service = await moysklad_client.find_wrap_service(wrap_type, wrap_size)
        finally:
            await _remove_wait(wait_msg)

        if wrap_service:
            wrap_base = wrap_service["price"]
            wrap_unit = calculate_price(wrap_base, quantity)
            wrap_total = wrap_unit * quantity
            total_price += wrap_total

            await state.update_data(
                wrap_service=_short_product_summary(wrap_service) | {
                    "wrap_type": wrap_service["wrap_type"],
                    "size": wrap_service["size"],
                },
                wrap_base_price=wrap_base,
                wrap_unit_price=wrap_unit,
                wrap_total_price=wrap_total,
            )
            lines.append(
                f"🎀 <b>Упаковка ({get_box_type_display(wrap_type)} {wrap_service['size']}):</b> "
                f"{format_price(wrap_unit)} ₽/шт"
            )
        else:
            lines.append("⚠️ <i>Услуга упаковки бумагой уточняется у оператора</i>")

    await state.update_data(total_price=total_price)

    lines += ["", f"<b>Ваш заказ ({quantity} шт): {format_price(total_price)} ₽</b>"]

    await state.set_state(OrderStates.showing_price)
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_price_result_keyboard(),
    )


# ============================================================
# Шаг 5 — После показа цены
# ============================================================


@router.callback_query(F.data == "price_ok")
async def on_price_ok(callback: CallbackQuery, state: FSMContext) -> None:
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
            paper_product=None, ribbon_product=None,
        )
        await _show_summary(callback.message, state)
    else:
        # Для wrap_only / box_and_wrap сразу спрашиваем получателя,
        # без предварительного вопроса «добавить пожелания?».
        await state.set_state(OrderStates.choosing_recipient)
        await callback.message.answer(
            "🎁 <b>Для кого подарок?</b>\n"
            "Это поможет мастеру подобрать подходящий дизайн упаковки",
            parse_mode="HTML",
            reply_markup=get_recipient_keyboard(),
        )


@router.callback_query(F.data == "price_change_type")
async def on_price_change_type(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    data = await state.get_data()
    shape = data.get("gift_shape", "regular")
    gift_name = data.get("gift_name", "подарок")

    kb = (
        get_packaging_type_keyboard_regular() if shape == "regular"
        else get_packaging_type_keyboard_irregular()
    )
    await callback.message.answer(
        f"Выберите способ упаковки для «{gift_name}»:",
        reply_markup=kb,
    )
    await state.set_state(OrderStates.choosing_packaging_type)


@router.callback_query(F.data == "price_retry")
async def on_price_retry(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(OrderStates.entering_dimensions)
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )


# ============================================================
# Шаг 6 — Получатель и повод (для wrap и box_and_wrap)
# ============================================================


@router.callback_query(OrderStates.choosing_recipient, F.data.startswith("recipient_"))
async def on_recipient(callback: CallbackQuery, state: FSMContext) -> None:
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


@router.callback_query(OrderStates.choosing_occasion, F.data.startswith("occasion_"))
async def on_occasion(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    choice = callback.data

    if choice == "occasion_skip":
        await state.update_data(occasion=None, occasion_display=None)
        await _collapse_buttons(callback, "🎉 Какой повод: пропущено")
        await _ask_design_choice(callback.message, state)
    elif choice == "occasion_other":
        await state.update_data(occasion_custom=True)
        await _collapse_buttons(callback, "🎉 Какой повод: другое")
        await callback.message.answer("Введите повод для подарка:")
    else:
        occasion_code, display = OCCASION_MAP[choice]
        await state.update_data(occasion=occasion_code, occasion_display=display)
        await _collapse_buttons(callback, f"🎉 Какой повод: {display}")
        await _ask_design_choice(callback.message, state)


@router.message(OrderStates.choosing_occasion)
async def on_occasion_custom_text(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("occasion_custom"):
        text = (message.text or "").strip()
        if not text:
            await message.answer("Пожалуйста, введите повод для подарка:")
            return
        await state.update_data(occasion=text, occasion_display=text, occasion_custom=False)
        await _ask_design_choice(message, state)


# ============================================================
# Шаг 6.5 — Выбор бумаги и ленты
# ============================================================


async def _ask_design_choice(message: Message, state: FSMContext) -> None:
    await state.set_state(OrderStates.choosing_paper)
    await message.answer(
        "🎨 <b>Хотите выбрать дизайн бумаги и ленты?</b>\n"
        "Или доверьте выбор нашему мастеру 😊",
        parse_mode="HTML",
        reply_markup=get_design_choice_prompt_keyboard(),
    )


@router.callback_query(OrderStates.choosing_paper, F.data == "design_trust_master")
async def on_trust_master_paper(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Бумага и лента: доверяю мастеру")
    await state.update_data(
        paper_product=None, ribbon_product=None,
        paper_trust_master=True, ribbon_trust_master=True,
    )
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_ribbon, F.data == "design_trust_master")
async def on_trust_master_ribbon(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🎀 Лента: доверяю мастеру")
    await state.update_data(ribbon_product=None, ribbon_trust_master=True)
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_paper, F.data == "design_choose")
async def on_choose_design(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Дизайн: выбираю сам")
    await _show_papers(callback.message, state, bot, show_all=False)


CATALOG_FETCH_TIMEOUT = 15  # сек на получение списка товаров из МС


async def _show_papers(
    message: Message, state: FSMContext, bot: Bot, show_all: bool
) -> None:
    data = await state.get_data()
    recipient = data.get("recipient_gender")
    occasion = data.get("occasion")
    quantity = data["quantity"]

    wait_msg = await _send_wait(message, "🎨 Загружаю доступную бумагу...")
    filtered: list[dict] = []

    try:
        async with _keep_typing(bot, message.chat.id):
            papers = await asyncio.wait_for(
                moysklad_client.get_products_in_folder(FOLDER_PAPER_U),
                timeout=CATALOG_FETCH_TIMEOUT,
            )
    except asyncio.TimeoutError:
        logger.warning("Загрузка списка бумаги: таймаут %ds", CATALOG_FETCH_TIMEOUT)
        await _remove_wait(wait_msg)
        await message.answer(
            "⚠️ Каталог бумаги долго отвечает. Мастер подберёт дизайн 🎨"
        )
        await state.update_data(
            paper_product=None, ribbon_product=None,
            paper_trust_master=True, ribbon_trust_master=True,
        )
        await _show_summary(message, state)
        return

    filtered = papers
    if not show_all and (recipient or occasion):
        _log_paper_filter_diagnostics(papers, recipient, occasion)

        # Каскад: (пол И повод) → пол → все. Ищем по максимально
        # конкретному критерию, смягчаем только если пусто.
        both = [
            p for p in papers
            if _matches_gender(p, recipient) and _matches_occasion(p, occasion)
        ]
        if both:
            filtered = both
            logger.info(
                "[paper-filter] tier=both: %d бумаг", len(both),
            )
        else:
            gender_only = [p for p in papers if _matches_gender(p, recipient)]
            if gender_only:
                filtered = gender_only
                logger.info(
                    "[paper-filter] tier=gender-only: %d бумаг "
                    "(комбо пол+повод не дало результатов)",
                    len(gender_only),
                )
            else:
                filtered = papers
                logger.info(
                    "[paper-filter] tier=all: %d бумаг "
                    "(ни комбо, ни пол не дали результатов)",
                    len(papers),
                )

    # С запасом — отсеем тех, у кого картинка не загрузилась.
    sampled = _sample_for_gallery(
        filtered, GALLERY_MAX_SHOWN * 2, show_all=show_all,
    )
    if not sampled:
        await _remove_wait(wait_msg)
        await message.answer(
            "Пока не удалось получить список бумаги из каталога. "
            "Мастер подберёт дизайн самостоятельно 🎨"
        )
        await state.update_data(
            paper_product=None, paper_trust_master=True,
        )
        await _show_summary(message, state)
        return

    async with _keep_typing(bot, message.chat.id):
        loaded = await _load_images_partial(sampled)

    if not loaded:
        await _remove_wait(wait_msg)
        await message.answer(
            "⚠️ Картинки бумаги не подгрузились. Мастер подберёт дизайн 🎨"
        )
        await state.update_data(
            paper_product=None, paper_trust_master=True,
        )
        await _show_summary(message, state)
        return

    to_show = loaded[:GALLERY_MAX_SHOWN]

    candidates_by_id = {p["id"]: _short_product_summary(p) for p in to_show}
    await state.update_data(paper_candidates=candidates_by_id)

    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="📄 <b>Доступная бумага:</b>",
        button_prefix="paper_",
        quantity=quantity,
        max_shown=GALLERY_MAX_SHOWN,
        show_all_button=not show_all and len(filtered) > GALLERY_MAX_SHOWN,
        show_trust_master=True,
        show_price=False,
        prompt_text="📄 <b>Выберите бумагу:</b>",
    )
    await _remove_wait(wait_msg)


@router.callback_query(OrderStates.choosing_paper, F.data == "paper___all__")
async def on_paper_show_all(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    await _show_papers(callback.message, state, bot, show_all=True)


@router.callback_query(OrderStates.choosing_paper, F.data == "paper___trust__")
async def on_paper_trust(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🎨 Бумага: доверяю мастеру")
    await state.update_data(paper_product=None, paper_trust_master=True)
    await state.set_state(OrderStates.choosing_ribbon)
    await _show_ribbons(callback.message, state, callback.bot)


@router.callback_query(OrderStates.choosing_paper, F.data.startswith("paper_"))
async def on_paper_chosen(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    paper_id = callback.data[len("paper_"):]
    if paper_id in ("__all__", "__trust__"):
        return

    data = await state.get_data()
    candidates = data.get("paper_candidates") or {}
    chosen = candidates.get(paper_id)
    if not chosen:
        await callback.message.answer("Эта бумага недоступна, выберите другую.")
        return

    await state.update_data(paper_product=chosen)
    paper_display = chosen.get("display_name") or chosen["name"]
    await _collapse_buttons(callback, f"📄 Бумага: {paper_display}")
    await state.set_state(OrderStates.choosing_ribbon)
    await _show_ribbons(callback.message, state, bot)


async def _show_ribbons(
    message: Message, state: FSMContext, bot: Bot, *, show_all: bool = False,
) -> None:
    data = await state.get_data()
    quantity = data["quantity"]

    wait_msg = await _send_wait(message, "🎀 Загружаю список лент...")
    ribbons: list[dict] = []
    try:
        async with _keep_typing(bot, message.chat.id):
            ribbons = await asyncio.wait_for(
                moysklad_client.get_products_in_folder_tree(FOLDER_RIBBONS_SALE),
                timeout=CATALOG_FETCH_TIMEOUT,
            )
    except asyncio.TimeoutError:
        logger.warning("Загрузка списка лент: таймаут %ds", CATALOG_FETCH_TIMEOUT)
        await _remove_wait(wait_msg)
        await state.update_data(ribbon_product=None, ribbon_trust_master=True)
        await message.answer(
            "⚠️ Каталог лент долго отвечает. Мастер подберёт ленту самостоятельно 🎀"
        )
        await _show_summary(message, state)
        return

    # Сэмплируем чуть с запасом — если у части лент нет картинок в МС,
    # после фильтрации останется хотя бы GALLERY_MAX_SHOWN.
    sampled = _sample_for_gallery(
        ribbons, GALLERY_MAX_SHOWN * 2, show_all=show_all,
    )
    if not sampled:
        await _remove_wait(wait_msg)
        await state.update_data(ribbon_product=None, ribbon_trust_master=True)
        await message.answer(
            "Пока не удалось получить список лент из каталога. "
            "Мастер подберёт ленту самостоятельно 🎀"
        )
        await _show_summary(message, state)
        return

    async with _keep_typing(bot, message.chat.id):
        loaded = await _load_images_partial(sampled)

    if not loaded:
        await _remove_wait(wait_msg)
        await state.update_data(ribbon_product=None, ribbon_trust_master=True)
        await message.answer(
            "⚠️ Картинки лент не подгрузились. Мастер подберёт ленту самостоятельно 🎀"
        )
        await _show_summary(message, state)
        return

    to_show = loaded[:GALLERY_MAX_SHOWN]

    # Снапшот кандидатов ПОСЛЕ загрузки — иначе в state попадут None-байты,
    # и саммари потом не сможет показать фото выбранной ленты.
    candidates_by_id = {p["id"]: _short_product_summary(p) for p in to_show}
    await state.update_data(ribbon_candidates=candidates_by_id)

    await _remove_wait(wait_msg)

    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="🎀 <b>Доступные ленты:</b>",
        button_prefix="ribbon_",
        quantity=quantity,
        max_shown=GALLERY_MAX_SHOWN,
        show_all_button=not show_all and len(ribbons) > GALLERY_MAX_SHOWN,
        show_trust_master=True,
        show_price=False,
        prompt_text="🎀 <b>Выберите ленту:</b>",
    )


@router.callback_query(OrderStates.choosing_ribbon, F.data == "ribbon___all__")
async def on_ribbon_show_all(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    await _show_ribbons(callback.message, state, bot, show_all=True)


@router.callback_query(OrderStates.choosing_ribbon, F.data == "ribbon___trust__")
async def on_ribbon_trust(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _collapse_buttons(callback, "🎀 Лента: доверяю мастеру")
    await state.update_data(ribbon_product=None, ribbon_trust_master=True)
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_ribbon, F.data.startswith("ribbon_"))
async def on_ribbon_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    ribbon_id = callback.data[len("ribbon_"):]
    if ribbon_id in ("__all__", "__trust__"):
        return

    data = await state.get_data()
    candidates = data.get("ribbon_candidates") or {}
    chosen = candidates.get(ribbon_id)
    if not chosen:
        await callback.message.answer("Эта лента недоступна, выберите другую.")
        return

    await state.update_data(ribbon_product=chosen)
    ribbon_display = chosen.get("display_name") or chosen["name"]
    await _collapse_buttons(callback, f"🎀 Лента: {ribbon_display}")
    await _show_summary(callback.message, state)


def _bool_attrs(product: dict) -> dict[str, bool]:
    """Плоский dict `{name: bool}` из attributes — удобен для фильтра и логов.

    У МС атрибуты приходят списком `[{"name": ..., "type": ..., "value": ...}]`;
    напрямую `attrs["Мужчине"]` не работает — сначала собираем dict.
    """
    out: dict[str, bool] = {}
    for a in product.get("attributes") or []:
        if a.get("type") == "boolean":
            out[a.get("name") or ""] = bool(a.get("value"))
    return out


def _is_universal_gender(product: dict) -> bool:
    """True, если у бумаги не выставлен ни один пол — считаем её подходящей всем."""
    return not (
        product.get("attr_male")
        or product.get("attr_female")
        or product.get("attr_child")
    )


def _is_universal_occasion(product: dict) -> bool:
    """True, если у бумаги не выставлен ни один повод — подходит к любому."""
    from bot.utils.moysklad import ALL_OCCASION_ATTRS
    attrs = _bool_attrs(product)
    return not any(attrs.get(name) for name in ALL_OCCASION_ATTRS)


def _matches_gender(product: dict, recipient: str | None) -> bool:
    if not recipient:
        return True
    if _is_universal_gender(product):
        return True
    if recipient == "female":
        return bool(product.get("attr_female"))
    if recipient == "male":
        return bool(product.get("attr_male"))
    if recipient == "child":
        return bool(product.get("attr_child"))
    return True


def _matches_occasion(product: dict, occasion: str | None) -> bool:
    if not occasion:
        return True
    from bot.utils.moysklad import OCCASION_ATTR_NAMES, OCCASION_FALLBACK_ATTR
    if _is_universal_occasion(product):
        return True
    target = OCCASION_ATTR_NAMES.get(occasion, OCCASION_FALLBACK_ATTR)
    return _bool_attrs(product).get(target, False)


def _log_paper_filter_diagnostics(
    papers: list[dict], recipient: str | None, occasion: str | None,
) -> None:
    """Диагностика фильтра: показывает реальные имена и значения атрибутов,
    чтобы быстро выявить рассинхрон между кодом и МС (например, атрибут
    назван 'Мужской' а не 'Мужчине')."""
    from bot.utils.moysklad import ALL_GENDER_ATTRS, ALL_OCCASION_ATTRS
    logger.info(
        "[paper-filter] recipient=%s occasion=%s | всего бумаг=%d",
        recipient, occasion, len(papers),
    )
    for p in papers:
        attrs = _bool_attrs(p)
        gender_true = sorted(k for k in ALL_GENDER_ATTRS if attrs.get(k))
        occasion_true = sorted(k for k in ALL_OCCASION_ATTRS if attrs.get(k))
        logger.info(
            "[paper-filter] %s | gender_true=%s occasion_true=%s | "
            "all_attrs=%s",
            p.get("name", "?"), gender_true, occasion_true, attrs,
        )


# ============================================================
# Шаг 7 — Саммари
# ============================================================


async def _show_summary(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    quantity = data.get("quantity", 1)
    total_price = data.get("total_price", 0)
    option = data.get("packaging_option", "")
    option_display = PACKAGING_OPTION_DISPLAY.get(option, option)

    # Медиагруппа — коробка, бумага, лента (из image_bytes, см. _short_product_summary)
    media = []
    if option in ("box_only", "box_and_wrap"):
        bp = data.get("box_product") or {}
        if bp.get("image_bytes"):
            box_dims = bp.get("dimensions") or {}
            dims_str = (
                f"{box_dims['length']}×{box_dims['width']}×{box_dims['height']} см"
                if box_dims else "размер уточнит мастер"
            )
            media.append(InputMediaPhoto(
                media=BufferedInputFile(bp["image_bytes"], filename=f"{bp['id']}.jpg"),
                caption=f"Коробка: {bp.get('display_name') or bp.get('name', '—')} {dims_str}",
            ))

    pp = data.get("paper_product") or {}
    if pp.get("image_bytes"):
        media.append(InputMediaPhoto(
            media=BufferedInputFile(pp["image_bytes"], filename=f"{pp['id']}.jpg"),
            caption=f"Бумага: {pp.get('display_name') or pp.get('name', '—')}",
        ))

    rp = data.get("ribbon_product") or {}
    if rp.get("image_bytes"):
        media.append(InputMediaPhoto(
            media=BufferedInputFile(rp["image_bytes"], filename=f"{rp['id']}.jpg"),
            caption=f"Лента: {rp.get('display_name') or rp.get('name', '—')}",
        ))

    if media:
        try:
            await message.bot.send_media_group(chat_id=message.chat.id, media=media)
        except Exception as e:
            logger.warning("Не удалось отправить медиагруппу саммари: %s", e)

    # Текстовое саммари
    lines = ["📋 <b>Итог вашего заказа:</b>\n"]
    lines.append(f"🎁 Подарок: {data.get('gift_name', '—')}")
    lines.append(f"🔢 Количество: {quantity} шт")
    lines.append(f"\n📦 <b>Упаковка:</b>")
    lines.append(f"  Тип: {option_display}")

    if option in ("box_only", "box_and_wrap"):
        bp = data.get("box_product") or {}
        dims = bp.get("dimensions") or {}
        dims_str = (
            f"{dims['length']}×{dims['width']}×{dims['height']} см"
            if dims else "размер уточнит мастер"
        )
        lines.append(
            f"  Коробка: {bp.get('display_name') or bp.get('name', '—')} ({dims_str})"
        )

    if option != "box_only":
        pp = data.get("paper_product")
        if pp:
            lines.append(f"  Бумага: {pp.get('display_name') or pp['name']}")
        elif data.get("paper_trust_master"):
            lines.append("  📄 Бумага: на усмотрение мастера")
        rp = data.get("ribbon_product")
        if rp:
            lines.append(f"  Лента: {rp.get('display_name') or rp['name']}")
        elif data.get("ribbon_trust_master"):
            lines.append("  🎀 Лента: на усмотрение мастера")
        ws = data.get("wrap_service")
        if ws:
            lines.append(
                f"  {get_box_type_display(ws['wrap_type'])} упаковка: {ws['size']}"
            )

    if option in ("box_only", "box_and_wrap"):
        warehouse = data.get("warehouse", "any")
        wh_display = {
            "taganka": "Таганка",
            "plyushchikha": "Плющиха",
            "any": "Любой",
        }.get(warehouse, warehouse)
        lines.append(
            f"📍 Пункт выдачи: {wh_display} "
            f"<i>(доставка обсуждается с менеджером)</i>"
        )

    lines.append(f"\n💰 Стоимость: {format_price(total_price)} ₽")

    if option != "box_only":
        details = []
        if data.get("recipient_display"):
            details.append(f"👤 Получатель: {data['recipient_display']}")
        if data.get("occasion_display"):
            details.append(f"🎉 Повод: {data['occasion_display']}")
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
# Шаг 8 — Подтверждение
# ============================================================


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_yes")
async def on_confirm_yes(
    callback: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    await callback.answer()
    data = await state.get_data()
    dims = data.get("dimensions", (0, 0, 0))
    option = data.get("packaging_option", "wrap_only")

    pkg_type = PackagingType.PAPER if option == "wrap_only" else PackagingType.BOX

    box_product = data.get("box_product") or {}
    paper_product = data.get("paper_product") or {}
    ribbon_product = data.get("ribbon_product") or {}

    order = Order(
        telegram_user_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
        status=OrderStatus.CONFIRMED,
        packaging_type=pkg_type,
        gift_name=data.get("gift_name"),
        gift_shape=data.get("gift_shape"),
        packaging_option=option,
        gift_length_cm=dims[0], gift_width_cm=dims[1], gift_height_cm=dims[2],
        quantity=data.get("quantity"),
        selected_box_code=box_product.get("uid"),
        selected_box_name=box_product.get("name"),
        box_design=box_product.get("name"),
        warehouse=data.get("warehouse"),
        price_retail=data.get("box_base_price") or data.get("wrap_base_price"),
        price_from_30=None,
        price_from_100=None,
        recipient_gender=data.get("recipient_gender"),
        occasion=data.get("occasion"),
        extra_notes=None,
        selected_ribbon=ribbon_product.get("uid"),
        selected_paper=paper_product.get("uid"),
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
    # ВАЖНО: state.clear() только ПОСЛЕ отправки нотификации — в data может
    # лежать telegram_user_id/telegram_username от самого раннего сообщения
    # клиента (см. on_gift_name), и оно надёжнее чем callback.from_user.
    await state.clear()


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_edit")
async def on_confirm_edit(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(OrderStates.entering_dimensions)
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_restart")
async def on_confirm_restart(callback: CallbackQuery, state: FSMContext) -> None:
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
    # Предпочитаем данные, сохранённые в FSM в on_gift_name, — это гарантированно
    # реальный клиент, а не кто-то из callback-ов (оператор, бот).
    client_user_id = data.get("telegram_user_id") or user.id
    client_username = data.get("telegram_username") or user.username
    username = (
        f"@{client_username}" if client_username else f"ID: {client_user_id}"
    )
    quantity = data.get("quantity", 1)
    total_price = data.get("total_price", 0)
    option = data.get("packaging_option", "")
    option_display = PACKAGING_OPTION_DISPLAY.get(option, option)
    now = datetime.now(MSK_TZ).strftime("%Y-%m-%d %H:%M")

    warehouse = data.get("warehouse", "")
    wh_display = {
        "taganka": "Таганка",
        "plyushchikha": "Плющиха",
        "any": "Любой",
    }.get(warehouse, "—")

    lines = [
        f"🔔 <b>НОВЫЙ ЗАКАЗ</b> #{str(order_id)[:8]}",
        f"👤 Клиент: {username} (ID: {client_user_id})",
    ]
    raw_input = data.get("raw_input")
    if raw_input:
        lines.append(f"💬 Запрос клиента: {raw_input}")
    lines.extend([
        f"🎁 Подарок: {data.get('gift_name', '—')}",
    ])
    gift_dims = data.get("dimensions")
    if gift_dims:
        lines.append(
            f"📏 Размеры подарка: {gift_dims[0]}×{gift_dims[1]}×{gift_dims[2]} см"
        )
    lines.append(f"📦 Упаковка: {option_display}")

    bp = data.get("box_product") or {}
    if option in ("box_only", "box_and_wrap") and bp:
        bd = bp.get("dimensions") or {}
        dims_str = f"{bd['length']}×{bd['width']}×{bd['height']}" if bd else "—"
        lines.append(
            f"  📦 Коробка {bp.get('display_name') or bp.get('name', '—')} {dims_str}: "
            f"{format_price(data.get('box_unit_price', 0))} ₽/шт "
            f"[{_format_product_id(bp)}]"
        )

    ws = data.get("wrap_service")
    if option in ("wrap_only", "box_and_wrap") and ws:
        lines.append(
            f"  🎀 Упаковка {get_box_type_display(ws['wrap_type'])} {ws['size']}: "
            f"{format_price(data.get('wrap_unit_price', 0))} ₽/шт "
            f"[{_format_product_id(ws)}]"
        )

    if option in ("box_only", "box_and_wrap"):
        lines.append(f"📍 Пункт выдачи: {wh_display}")

    lines.extend([
        f"🔢 Количество: {quantity} шт",
        f"💰 Сумма: {format_price(total_price)} ₽",
    ])

    if option != "box_only":
        if data.get("recipient_display"):
            lines.append(f"👤 Получатель: {data['recipient_display']}")
        if data.get("occasion_display"):
            lines.append(f"🎉 Повод: {data['occasion_display']}")
        pp = data.get("paper_product")
        if pp:
            lines.append(
                f"📄 Бумага: {pp.get('display_name') or pp['name']} "
                f"[{_format_product_id(pp)}]"
            )
        elif data.get("paper_trust_master"):
            lines.append("📄 Бумага: на усмотрение мастера (клиент не выбирал)")
        rp = data.get("ribbon_product")
        if rp:
            lines.append(
                f"🎀 Лента: {rp.get('display_name') or rp['name']} "
                f"[{_format_product_id(rp)}]"
            )
        elif data.get("ribbon_trust_master"):
            lines.append("🎀 Лента: на усмотрение мастера (клиент не выбирал)")

    lines.append(f"🕐 {now} МСК")

    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=get_operator_keyboard(client_user_id),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора: %s", e)


async def _notify_operator_custom(
    bot: Bot, user, dims: tuple, quantity: int, order_type: str
) -> None:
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
# Callbacks из GPT-чата и от оператора
# ============================================================


@router.callback_query(F.data == "start_order")
async def on_start_order_from_chat(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(OrderStates.entering_gift_name)
    await callback.message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )


@router.callback_query(F.data == "main_menu")
async def on_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await callback.message.answer(
        "Выберите действие:",
        reply_markup=get_start_keyboard(),
    )


@router.callback_query(F.data.startswith("op_take_"))
async def on_operator_take(callback: CallbackQuery) -> None:
    await callback.answer("Вы взяли заказ в работу ✅")
    await callback.message.edit_text(
        callback.message.text + "\n\n✅ Взято в работу: "
        + (callback.from_user.full_name or "оператор"),
        parse_mode="HTML",
    )
