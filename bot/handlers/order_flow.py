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
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from sqlalchemy import select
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
    nav_only_keyboard,
    with_nav,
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
from bot.utils.order_persistence import (
    mark_draft_confirmed_now,
    upsert_draft_step,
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
IMAGE_LOAD_TIMEOUT = 40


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


async def _hide_buttons(callback: CallbackQuery) -> None:
    """
    Просто убирает клавиатуру с сообщения, на которое нажали, не меняя текст.
    Защищает от двойного нажатия: после клика клиент уже не увидит другие
    варианты с того же сообщения. Использовать в начале каждого callback-а,
    где не подходят _collapse_buttons (надо сохранить текст) или
    _select_and_confirm (надо отправить новое подтверждение).
    """
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def _collapse_buttons(callback: CallbackQuery, result_text: str) -> None:
    try:
        await callback.message.edit_text(result_text, parse_mode="HTML")
    except Exception:
        pass


async def _select_and_confirm(callback: CallbackQuery, result_text: str) -> None:
    """
    Используется при выборе товара из пагинированной галереи.

    Убирает клавиатуру с того сообщения, на кнопку которого нажал клиент
    (оно может быть из любой страницы), а подтверждение выбора отправляет
    как НОВОЕ сообщение в конец чата — чтобы оно не «зависало» в середине
    переписки между страницами галереи.
    """
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(result_text, parse_mode="HTML")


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
            if isinstance(b.get("stock"), dict) and (
                b["stock"]["total"] >= quantity
                or b["stock"]["total"] == STOCK_UNKNOWN  # API недоступен — показываем коробку
            )
        ]
        if available:
            collected.extend(available)
            if len(collected) >= min_variants:
                break
    return collected


def _filter_papers_cascade(
    papers: list[dict],
    recipient: str | None,
    occasion: str | None,
) -> list[dict]:
    """
    Применяет каскад фильтров к списку бумаги и возвращает подходящие.

    Тиры (от строгого к мягкому):
      1. пол И повод — оба совпадают;
      2. пол И нейтральный повод (бумага без единого повода True);
      3. только пол — повод игнорируем;
      4. всё — если ни один тир не дал результата.
    """
    if not (recipient or occasion):
        return list(papers)

    _log_paper_filter_diagnostics(papers, recipient, occasion)

    both = [p for p in papers if _matches_gender(p, recipient) and _matches_occasion(p, occasion)]
    if both:
        logger.info("[paper-filter] tier=both: %d бумаг", len(both))
        return both

    gender_neutral = [
        p for p in papers
        if _matches_gender(p, recipient) and _is_universal_occasion(p)
    ]
    if gender_neutral:
        logger.info("[paper-filter] tier=gender+neutral-occasion: %d бумаг", len(gender_neutral))
        return gender_neutral

    gender_only = [p for p in papers if _matches_gender(p, recipient)]
    if gender_only:
        logger.info("[paper-filter] tier=gender-only: %d бумаг", len(gender_only))
        return gender_only

    logger.info("[paper-filter] tier=all: %d бумаг", len(papers))
    return list(papers)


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
        await upsert_draft_step(state, message.from_user, "asking_tech_box")
        await message.answer(
            f"📦 Техника обычно продаётся в прямоугольной коробке.\n"
            f"Ваш {gift_name} уже в коробке или без неё?",
            reply_markup=with_nav(InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="📦 В коробке", callback_data="tech_in_box"),
                    InlineKeyboardButton(text="🔓 Без коробки", callback_data="tech_no_box"),
                ],
            ])),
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
            reply_markup=with_nav(get_packaging_type_keyboard_regular()),
        )
    else:
        await message.answer(
            f"🎁 {gift_name} — нестандартная форма.\n\n"
            "Для нестандартных форм упаковка в бумагу может выглядеть "
            "менее аккуратно — мы рекомендуем коробку, но выбор за вами 😊\n\n"
            "Выберите способ упаковки:",
            parse_mode="HTML",
            reply_markup=with_nav(get_packaging_type_keyboard_irregular()),
        )
    await state.set_state(OrderStates.choosing_packaging_type)
    await upsert_draft_step(state, message.from_user, "choosing_packaging_type")


# ============================================================
# Шаг 1.5 — Техника в коробке / без
# ============================================================


@router.callback_query(OrderStates.asking_tech_box, F.data == "tech_in_box")
async def on_tech_in_box(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    await callback.answer()
    await _hide_buttons(callback)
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
    await _hide_buttons(callback)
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
            reply_markup=with_nav(get_quantity_keyboard()),
        )
        await state.set_state(OrderStates.entering_quantity)
        await upsert_draft_step(state, callback.from_user, "entering_quantity")
    else:
        await state.set_state(OrderStates.entering_dimensions)
        await upsert_draft_step(state, callback.from_user, "entering_dimensions")
        await callback.message.answer(
            "Введите три размера подарка в сантиметрах — длину, ширину и высоту.\n"
            "💡 Если подарок составной — измерьте все предметы, сложенные вместе.\n\n"
            "Пример: <code>30 20 15</code>",
            parse_mode="HTML",
        )
        await callback.message.answer(
            "Если ошиблись — кнопки ниже:",
            reply_markup=nav_only_keyboard(),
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
    await upsert_draft_step(state, message.from_user, "entering_quantity")
    await message.answer(
        f"✅ Размеры подарка: {length}×{width}×{height} см\n\n"
        "Сколько подарков упаковать?",
        reply_markup=with_nav(get_quantity_keyboard()),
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
    await upsert_draft_step(state, callback.from_user, "entering_dimensions")
    await callback.message.answer(
        "Введите новые размеры подарка в сантиметрах — длину, ширину и высоту.\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )
    await callback.message.answer(
        "Если ошиблись — кнопки ниже:",
        reply_markup=nav_only_keyboard(),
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
    await upsert_draft_step(state, message.from_user, "showing_price")
    await message.answer(
        f"🎀 <b>Упаковка подобрана!</b>\n"
        f"Тип: {type_display} {wrap_service['size']}\n\n"
        f"💰 <b>Стоимость:</b> {format_price(unit_price)} ₽/шт\n"
        f"<b>Ваш заказ ({quantity} шт): {format_price(total_price)} ₽</b>",
        parse_mode="HTML",
        reply_markup=with_nav(get_price_result_keyboard()),
    )


async def _reject_wrap(
    message: Message, bot: Bot,
    dims: tuple, quantity: int, state: FSMContext,
) -> None:
    await message.answer(
        "К сожалению, подходящей упаковки в наличии нет. "
        "Наш специалист свяжется с вами! 📞"
    )
    await _notify_operator_custom(
        bot, message.from_user, dims, quantity, "бумага+лента", state=state,
    )
    await state.set_state(OrderStates.free_chat)


# ============================================================
# ВЕТКА Б: Коробка / Коробка + бумага + лента
# ============================================================


async def _handle_box_selection(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    """
    Ветка коробок: подбираем подходящие коробки, сохраняем пул в state
    и показываем первую страницу галереи (10 штук).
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
            await moysklad_client.attach_stocks(candidates, folder_id=FOLDER_BOXES)
            min_size_group = _narrow_to_min_available_size(candidates, quantity)

            if not min_size_group:
                await _remove_wait(wait_msg)
                await _reject_box(message, bot, dims, quantity, state)
                return

            logger.info(
                "[boxes] Подобрано %d коробок, мин. группа %s: %d шт",
                len(candidates), _box_size_key(min_size_group[0]), len(min_size_group),
            )
    except Exception:
        await _remove_wait(wait_msg)
        raise

    # Сохраняем весь пул в state — пагинация читает отсюда
    await state.update_data(
        box_pool=min_size_group,
        box_pool_offset=0,
        box_candidates={},
    )
    await _remove_wait(wait_msg)
    await _show_box_page(message, state, bot)


async def _show_box_page(message: Message, state: FSMContext, bot: Bot) -> None:
    """
    Загружает и показывает очередную страницу галереи коробок (до 10 штук).
    Читает box_pool и box_pool_offset из FSM state, обновляет смещение.
    """
    data = await state.get_data()
    pool: list[dict] = data.get("box_pool") or []
    offset: int = data.get("box_pool_offset") or 0
    quantity: int = data["quantity"]

    page = pool[offset: offset + GALLERY_MAX_SHOWN]
    if not page:
        await message.answer("Все варианты коробок уже показаны.")
        return

    wait_msg = await _send_wait(message, "📦 Загружаю картинки коробок...")
    async with _keep_typing(bot, message.chat.id):
        loaded = await _load_images_partial(page)

    # Если картинки не загрузились — показываем текстом
    to_show = loaded if loaded else page
    for i, p in enumerate(to_show, 1 + offset):
        logger.info(
            "[box-preview] %d. %s | img=%s",
            i, p.get("display_name") or p["name"], bool(p.get("image_bytes")),
        )

    new_offset = offset + GALLERY_MAX_SHOWN
    has_more = new_offset < len(pool)

    # Накапливаем кандидатов по всем страницам
    existing = data.get("box_candidates") or {}
    new_cands = {p["id"]: _short_product_summary(p) for p in to_show}
    await state.update_data(
        box_pool_offset=new_offset,
        box_candidates={**existing, **new_cands},
    )

    logger.info(
        "[box-gallery] offset=%d..%d / %d, shown=%d, has_more=%s",
        offset, new_offset, len(pool), len(to_show), has_more,
    )

    await _remove_wait(wait_msg)
    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="📦 <b>Подобрали для вас коробки:</b>",
        button_prefix="box_",
        quantity=quantity,
        index_offset=offset,
        show_more_button=has_more,
        show_trust_master=False,
        prompt_text="📦 <b>Выберите дизайн коробки:</b>",
    )
    await message.answer(
        "Если ошиблись — вернитесь на шаг назад или начните заново:",
        reply_markup=nav_only_keyboard(),
    )
    await state.set_state(OrderStates.choosing_box_design)
    await upsert_draft_step(state, message.from_user, "choosing_box_design")


async def _reject_box(
    message: Message, bot: Bot,
    dims: tuple, quantity: int, state: FSMContext,
) -> None:
    await message.answer(
        "К сожалению, коробок подходящего размера в достаточном количестве "
        "нет в наличии. Наш специалист свяжется с вами! 📞"
    )
    await _notify_operator_custom(
        bot, message.from_user, dims, quantity, "коробка", state=state,
    )
    await state.set_state(OrderStates.free_chat)


# --- Callbacks для галереи коробок ---


@router.callback_query(OrderStates.choosing_box_design, F.data == "box___more__")
async def on_box_show_more(
    callback: CallbackQuery, state: FSMContext, bot: Bot,
) -> None:
    """Показать следующие 10 коробок из сохранённого пула."""
    await callback.answer()
    await _show_box_page(callback.message, state, bot)


@router.callback_query(OrderStates.choosing_box_design, F.data.startswith("box_"))
async def on_box_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбрана конкретная коробка."""
    await callback.answer()
    product_id = callback.data[len("box_"):]
    if product_id in ("__all__", "__more__", "__trust__"):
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
    await _select_and_confirm(callback, f"📦 Коробка: {display}")

    # Если коробка есть на обоих складах — спрашиваем, если нет — выбираем за клиента
    t = stock_info.get("Таганка", 0)
    p = stock_info.get("Плющиха", 0)
    both_available = t >= quantity and p >= quantity

    if both_available:
        await state.set_state(OrderStates.choosing_warehouse)
        await upsert_draft_step(state, callback.from_user, "choosing_warehouse")
        await callback.message.answer(
            f"✅ Дизайн <b>{display}</b> выбран!\n\n"
            f"Эта коробка доступна в двух пунктах выдачи:\n"
            f"📍 Таганка\n"
            f"📍 Плющиха\n\n"
            f"Какой пункт вам удобнее?\n\n"
            f"💬 <i>Детали доставки или самовывоза менеджер уточнит при подтверждении заказа</i>",
            parse_mode="HTML",
            reply_markup=with_nav(get_warehouse_keyboard()),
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
    await upsert_draft_step(state, message.from_user, "showing_price")
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=with_nav(get_price_result_keyboard()),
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
        await upsert_draft_step(state, callback.from_user, "choosing_recipient")
        await callback.message.answer(
            "🎁 <b>Для кого подарок?</b>\n"
            "Это поможет мастеру подобрать подходящий дизайн упаковки",
            parse_mode="HTML",
            reply_markup=with_nav(get_recipient_keyboard()),
        )


@router.callback_query(F.data == "price_change_type")
async def on_price_change_type(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _hide_buttons(callback)
    data = await state.get_data()
    shape = data.get("gift_shape", "regular")
    gift_name = data.get("gift_name", "подарок")

    kb = (
        get_packaging_type_keyboard_regular() if shape == "regular"
        else get_packaging_type_keyboard_irregular()
    )
    await callback.message.answer(
        f"Выберите способ упаковки для «{gift_name}»:",
        reply_markup=with_nav(kb),
    )
    await state.set_state(OrderStates.choosing_packaging_type)
    await upsert_draft_step(state, callback.from_user, "choosing_packaging_type")


@router.callback_query(F.data == "price_retry")
async def on_price_retry(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _hide_buttons(callback)
    await state.set_state(OrderStates.entering_dimensions)
    await upsert_draft_step(state, callback.from_user, "entering_dimensions")
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )
    await callback.message.answer(
        "Если ошиблись — кнопки ниже:",
        reply_markup=nav_only_keyboard(),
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
    await upsert_draft_step(state, callback.from_user, "choosing_occasion")
    await callback.message.answer(
        "🎉 <b>Какой повод?</b>",
        parse_mode="HTML",
        reply_markup=with_nav(get_occasion_keyboard()),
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
    await _show_papers(callback.message, state, bot, first_page=True)


CATALOG_FETCH_TIMEOUT = 60  # сек на получение списка товаров из МС


async def _show_papers(
    message: Message, state: FSMContext, bot: Bot, *, first_page: bool = True,
) -> None:
    """
    Показывает страницу галереи бумаги.

    При first_page=True загружает весь отфильтрованный список из МС,
    перемешивает и сохраняет как пул в FSM state. При last_page=False читает
    пул из state (API не вызывается) и показывает следующие GALLERY_MAX_SHOWN.
    """
    data = await state.get_data()
    recipient = data.get("recipient_gender")
    occasion = data.get("occasion")
    quantity = data["quantity"]

    pool: list[dict] = []
    offset: int = 0

    if first_page:
        wait_msg = await _send_wait(message, "🎨 Загружаю доступную бумагу...")
        try:
            async with _keep_typing(bot, message.chat.id):
                papers = await asyncio.wait_for(
                    moysklad_client.get_products_in_folder(FOLDER_PAPER_U),
                    timeout=CATALOG_FETCH_TIMEOUT,
                )
        except asyncio.TimeoutError:
            logger.warning("Загрузка списка бумаги: таймаут %ds", CATALOG_FETCH_TIMEOUT)
            await _remove_wait(wait_msg)
            await message.answer("⚠️ Каталог бумаги долго отвечает. Мастер подберёт дизайн 🎨")
            await state.update_data(
                paper_product=None, ribbon_product=None,
                paper_trust_master=True, ribbon_trust_master=True,
            )
            await _show_summary(message, state)
            return

        filtered = _filter_papers_cascade(papers, recipient, occasion)
        random.shuffle(filtered)

        # ВАЖНО: candidates НЕ сбрасываем. Если на клиента сработала гонка
        # (два первых раза _show_papers стартовали параллельно), сброс
        # затёр бы ID из предыдущей подборки и кнопки с неё стали бы
        # «недоступны». Чистят candidates только back-хелперы.
        await state.update_data(paper_pool=filtered, paper_pool_offset=0)
        pool = filtered
        offset = 0
    else:
        wait_msg = await _send_wait(message, "🎨 Загружаю ещё варианты бумаги...")
        pool = data.get("paper_pool") or []
        offset = data.get("paper_pool_offset") or 0

    if not pool:
        await _remove_wait(wait_msg)
        await message.answer(
            "Пока не удалось получить список бумаги из каталога. "
            "Мастер подберёт дизайн самостоятельно 🎨"
        )
        await state.update_data(paper_product=None, paper_trust_master=True)
        await _show_summary(message, state)
        return

    page = pool[offset: offset + GALLERY_MAX_SHOWN]
    if not page:
        await _remove_wait(wait_msg)
        await message.answer("Все варианты бумаги уже показаны.")
        return

    async with _keep_typing(bot, message.chat.id):
        loaded = await _load_images_partial(page)

    loaded_ids = {p["id"] for p in loaded}
    text_only = [p for p in page if p["id"] not in loaded_ids]
    to_show = loaded + text_only

    new_offset = offset + GALLERY_MAX_SHOWN
    has_more = new_offset < len(pool)

    # Накапливаем кандидатов по всем страницам — кнопки любого сообщения кликабельны
    data = await state.get_data()
    existing = data.get("paper_candidates") or {}
    new_cands = {p["id"]: _short_product_summary(p) for p in to_show}
    await state.update_data(
        paper_pool_offset=new_offset,
        paper_candidates={**existing, **new_cands},
    )

    logger.info(
        "[paper-gallery] offset=%d..%d / %d, shown=%d, has_more=%s, names=%s",
        offset, new_offset, len(pool), len(to_show), has_more,
        [p.get("name", "?")[:30] for p in to_show],
    )
    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="📄 <b>Доступная бумага:</b>",
        button_prefix="paper_",
        quantity=quantity,
        index_offset=offset,
        show_more_button=has_more,
        show_trust_master=True,
        show_price=False,
        prompt_text="📄 <b>Выберите бумагу:</b>",
    )
    await _remove_wait(wait_msg)
    await message.answer(
        "Если ошиблись — вернитесь на шаг назад или начните заново:",
        reply_markup=nav_only_keyboard(),
    )
    await upsert_draft_step(state, message.from_user, "choosing_paper")


@router.callback_query(OrderStates.choosing_paper, F.data == "paper___more__")
async def on_paper_show_more(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    await _show_papers(callback.message, state, bot, first_page=False)


@router.callback_query(OrderStates.choosing_paper, F.data == "paper___trust__")
async def on_paper_trust(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _select_and_confirm(callback, "🎨 Бумага: доверяю мастеру")
    await state.update_data(paper_product=None, paper_trust_master=True)
    await state.set_state(OrderStates.choosing_ribbon)
    await _show_ribbons(callback.message, state, callback.bot)


@router.callback_query(OrderStates.choosing_paper, F.data.startswith("paper_"))
async def on_paper_chosen(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    paper_id = callback.data[len("paper_"):]
    if paper_id in ("__all__", "__more__", "__trust__"):
        return

    data = await state.get_data()
    candidates = data.get("paper_candidates") or {}
    chosen = candidates.get(paper_id)
    if not chosen:
        await callback.message.answer("Эта бумага недоступна, выберите другую.")
        return

    await state.update_data(paper_product=chosen)
    paper_display = chosen.get("display_name") or chosen["name"]
    await _select_and_confirm(callback, f"📄 Бумага: {paper_display}")
    await state.set_state(OrderStates.choosing_ribbon)
    await _show_ribbons(callback.message, state, bot)


async def _show_ribbons(
    message: Message, state: FSMContext, bot: Bot, *, first_page: bool = True,
) -> None:
    """
    Показывает страницу галереи лент.

    При first_page=True загружает полный список лент из МС, перемешивает
    и сохраняет как пул. При first_page=False читает пул из state.
    """
    data = await state.get_data()
    quantity = data["quantity"]

    pool: list[dict] = []
    offset: int = 0

    if first_page:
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

        random.shuffle(ribbons)
        # ВАЖНО: candidates НЕ сбрасываем. Если на клиента сработала гонка
        # (два первых раза _show_ribbons стартовали параллельно), сброс
        # затёр бы ID из предыдущей подборки и кнопки с неё стали бы
        # «недоступны». Чистят candidates только back-хелперы.
        await state.update_data(ribbon_pool=ribbons, ribbon_pool_offset=0)
        pool = ribbons
        offset = 0
    else:
        wait_msg = await _send_wait(message, "🎀 Загружаю ещё варианты лент...")
        pool = data.get("ribbon_pool") or []
        offset = data.get("ribbon_pool_offset") or 0

    if not pool:
        await _remove_wait(wait_msg)
        await state.update_data(ribbon_product=None, ribbon_trust_master=True)
        await message.answer(
            "Пока не удалось получить список лент из каталога. "
            "Мастер подберёт ленту самостоятельно 🎀"
        )
        await _show_summary(message, state)
        return

    page = pool[offset: offset + GALLERY_MAX_SHOWN]
    if not page:
        await _remove_wait(wait_msg)
        await message.answer("Все варианты лент уже показаны.")
        return

    async with _keep_typing(bot, message.chat.id):
        loaded = await _load_images_partial(page)

    loaded_ids = {p["id"] for p in loaded}
    text_only = [p for p in page if p["id"] not in loaded_ids]
    to_show = loaded + text_only

    new_offset = offset + GALLERY_MAX_SHOWN
    has_more = new_offset < len(pool)

    # Накапливаем кандидатов по всем страницам — кнопки любого сообщения кликабельны
    data = await state.get_data()
    existing = data.get("ribbon_candidates") or {}
    new_cands = {p["id"]: _short_product_summary(p) for p in to_show}
    merged = {**existing, **new_cands}
    await state.update_data(
        ribbon_pool_offset=new_offset,
        ribbon_candidates=merged,
    )
    logger.info(
        "[ribbon-gallery] first=%s offset=%d..%d / pool=%d | existing=%d new=%d merged=%d",
        first_page, offset, new_offset, len(pool),
        len(existing), len(new_cands), len(merged),
    )

    await _remove_wait(wait_msg)
    await show_products_gallery(
        bot=bot, chat_id=message.chat.id, products=to_show,
        title="🎀 <b>Доступные ленты:</b>",
        button_prefix="ribbon_",
        quantity=quantity,
        index_offset=offset,
        show_more_button=has_more,
        show_trust_master=True,
        show_price=False,
        prompt_text="🎀 <b>Выберите ленту:</b>",
    )
    await message.answer(
        "Если ошиблись — вернитесь на шаг назад или начните заново:",
        reply_markup=nav_only_keyboard(),
    )
    await upsert_draft_step(state, message.from_user, "choosing_ribbon")


@router.callback_query(OrderStates.choosing_ribbon, F.data == "ribbon___more__")
async def on_ribbon_show_more(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await callback.answer()
    await _show_ribbons(callback.message, state, bot, first_page=False)


@router.callback_query(OrderStates.choosing_ribbon, F.data == "ribbon___trust__")
async def on_ribbon_trust(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _select_and_confirm(callback, "🎀 Лента: доверяю мастеру")
    await state.update_data(ribbon_product=None, ribbon_trust_master=True)
    await _show_summary(callback.message, state)


@router.callback_query(OrderStates.choosing_ribbon, F.data.startswith("ribbon_"))
async def on_ribbon_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    ribbon_id = callback.data[len("ribbon_"):]
    if ribbon_id in ("__all__", "__more__", "__trust__"):
        return

    data = await state.get_data()
    candidates = data.get("ribbon_candidates") or {}
    chosen = candidates.get(ribbon_id)
    logger.info(
        "[ribbon-pick] ribbon_id=%s | в candidates=%s | размер candidates=%d | ids=%s",
        ribbon_id, ribbon_id in candidates, len(candidates),
        list(candidates.keys())[:5],
    )
    if not chosen:
        await callback.message.answer("Эта лента недоступна, выберите другую.")
        return

    await state.update_data(ribbon_product=chosen)
    ribbon_display = chosen.get("display_name") or chosen["name"]
    await _select_and_confirm(callback, f"🎀 Лента: {ribbon_display}")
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
    await upsert_draft_step(state, message.from_user, "confirming_order")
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
    await _hide_buttons(callback)
    data = await state.get_data()

    # Если у клиента нет @username — нужно сначала запросить контакт,
    # иначе оператор не сможет с ним связаться.
    client_username = data.get("telegram_username") or callback.from_user.username
    if not client_username:
        await state.set_state(OrderStates.awaiting_contact_info)
        await upsert_draft_step(state, callback.from_user, "awaiting_contact_info")
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📞 Поделиться номером", request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await callback.message.answer(
            "У вас не указан @username в Telegram.\n\n"
            "Пожалуйста, оставьте контакт, чтобы мы могли связаться с вами по заказу:\n\n"
            "• Нажмите кнопку «📞 Поделиться номером», или\n"
            "• Напишите ваш @username (если установите его), телефон или удобный способ связи",
            reply_markup=kb,
        )
        return

    await _finalize_confirmed_order(
        callback.message, callback.from_user, state, bot, session,
    )


@router.message(OrderStates.awaiting_contact_info, F.contact)
async def on_contact_shared(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Клиент нажал «Поделиться номером» — пришёл Contact-объект."""
    contact = message.contact
    parts = [contact.phone_number]
    if contact.first_name or contact.last_name:
        name = " ".join(filter(None, [contact.first_name, contact.last_name]))
        parts.append(f"({name})")
    manual_contact = " ".join(parts).strip()

    await state.update_data(manual_contact=manual_contact)
    await message.answer(
        "Спасибо! Принял ваш контакт ✅",
        reply_markup=ReplyKeyboardRemove(),
    )
    await _finalize_confirmed_order(message, message.from_user, state, bot, session)


@router.message(OrderStates.awaiting_contact_info)
async def on_contact_text(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession
) -> None:
    """Клиент написал контакт текстом."""
    text = (message.text or "").strip()
    # Валидация: длина 3..100 и не одно слово-«мусор».
    if len(text) < 3 or len(text) > 100:
        await message.answer(
            "Контакт слишком короткий или длинный. "
            "Введите ваш @username, телефон или имя — от 3 до 100 символов."
        )
        return
    junk_words = {"да", "нет", "ок", "ага", "угу", "хз", "."}
    if text.lower() in junk_words:
        await message.answer(
            "Похоже на случайный ввод. Пожалуйста, оставьте реальный контакт — "
            "@username, телефон или имя."
        )
        return

    await state.update_data(manual_contact=text)
    await message.answer(
        "Спасибо! Принял ваш контакт ✅",
        reply_markup=ReplyKeyboardRemove(),
    )
    await _finalize_confirmed_order(message, message.from_user, state, bot, session)


async def _finalize_confirmed_order(
    message: Message,
    user,
    state: FSMContext,
    bot: Bot,
    session: AsyncSession,
) -> None:
    """
    Финал процесса оформления: сохранить заказ в БД, отправить уведомление
    оператору, очистить FSM-state. Вызывается из on_confirm_yes (если есть
    @username) и из on_contact_shared/on_contact_text (если username нет).
    """
    data = await state.get_data()
    dims = data.get("dimensions", (0, 0, 0))
    option = data.get("packaging_option", "wrap_only")
    pkg_type = PackagingType.PAPER if option == "wrap_only" else PackagingType.BOX

    box_product = data.get("box_product") or {}
    paper_product = data.get("paper_product") or {}
    ribbon_product = data.get("ribbon_product") or {}

    # Если у клиента уже есть черновик — обновляем, иначе создаём новый.
    draft_id_str = data.get("draft_order_id")
    order: Order | None = None
    if draft_id_str:
        result = await session.execute(
            select(Order).where(Order.id == uuid.UUID(draft_id_str))
        )
        order = result.scalar_one_or_none()

    if order is None:
        order = Order(
            telegram_user_id=user.id,
            telegram_username=user.username,
        )
        session.add(order)

    order.status = OrderStatus.CONFIRMED
    order.packaging_type = pkg_type
    order.gift_name = data.get("gift_name")
    order.gift_shape = data.get("gift_shape")
    order.packaging_option = option
    order.gift_length_cm = dims[0]
    order.gift_width_cm = dims[1]
    order.gift_height_cm = dims[2]
    order.quantity = data.get("quantity")
    order.selected_box_code = box_product.get("uid")
    order.selected_box_name = box_product.get("name")
    order.box_design = box_product.get("name")
    order.warehouse = data.get("warehouse")
    order.price_retail = data.get("box_base_price") or data.get("wrap_base_price")
    order.recipient_gender = data.get("recipient_gender")
    order.occasion = data.get("occasion")
    order.selected_ribbon = ribbon_product.get("uid")
    order.selected_paper = paper_product.get("uid")
    order.manual_contact = data.get("manual_contact")
    # Подтвердил заказ — отменяем будущие уведомления об отвале.
    order.notified_abandoned = True
    await session.commit()

    await message.answer(
        "Отлично! 🎉 Ваш заказ принят. Наш специалист свяжется с вами "
        "в ближайшее время для уточнения деталей оплаты и доставки/самовывоза.\n\n"
        "Мы работаем с 10:00 до 20:00 ежедневно.",
        reply_markup=get_start_keyboard(),
    )

    await _notify_operator_order(bot, user, data, order.id)
    # ВАЖНО: state.clear() только ПОСЛЕ отправки нотификации — в data может
    # лежать telegram_user_id/telegram_username от самого раннего сообщения
    # клиента (см. on_gift_name), и оно надёжнее чем callback.from_user.
    await state.clear()


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_edit")
async def on_confirm_edit(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _hide_buttons(callback)
    await state.set_state(OrderStates.entering_dimensions)
    await upsert_draft_step(state, callback.from_user, "entering_dimensions")
    await callback.message.answer(
        "Введите новые размеры подарка (длина, ширина, высота в см).\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )
    await callback.message.answer(
        "Если ошиблись — кнопки ниже:",
        reply_markup=nav_only_keyboard(),
    )


@router.callback_query(OrderStates.confirming_order, F.data == "confirm_restart")
async def on_confirm_restart(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await _hide_buttons(callback)
    await state.clear()
    await state.set_state(OrderStates.entering_gift_name)
    await state.update_data(
        telegram_user_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
    )
    await upsert_draft_step(state, callback.from_user, "entering_gift_name")
    await callback.message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await callback.message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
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
    manual_contact = data.get("manual_contact")
    username = f"@{client_username}" if client_username else f"ID: {client_user_id}"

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

    gift_dims = data.get("dimensions")
    dims_str = (
        f"{gift_dims[0]}×{gift_dims[1]}×{gift_dims[2]} см"
        if gift_dims else "—"
    )

    # 1. Номер заказа
    lines = [f"🔔 <b>НОВЫЙ ЗАКАЗ #{str(order_id)[:8]}</b>", ""]

    # 2. Клиент
    lines.append(f"👤 <b>Клиент:</b> {username} (ID: {client_user_id})")
    if not client_username and manual_contact:
        lines.append(f"   📞 Контакт от клиента: <b>{manual_contact}</b>")
    elif not client_username:
        lines.append(f"   ⚠️ Без @username — связаться можно только через пересланное сообщение")

    # 3. Подарок (+ оригинальный запрос клиента)
    lines.append(f"🎁 <b>Подарок:</b> {data.get('gift_name', '—')}")
    raw_input = data.get("raw_input")
    if raw_input:
        lines.append(f"   💬 Запрос: {raw_input}")

    # 4. Количество
    lines.append(f"🔢 <b>Количество:</b> {quantity} шт")

    # 5. Размеры подарка
    lines.append(f"📏 <b>Размеры подарка:</b> {dims_str}")

    # 6. Получатель
    recipient = data.get("recipient_display")
    lines.append(f"🧑 <b>Получатель:</b> {recipient if recipient else '—'}")

    # 7. Повод
    occasion = data.get("occasion_display")
    lines.append(f"🎉 <b>Повод:</b> {occasion if occasion else '—'}")

    lines.append("")

    # 8. Конфигурация упаковки
    lines.append(f"📦 <b>Конфигурация:</b> {option_display}")

    # 9. Дизайны + цены
    bp = data.get("box_product") or {}
    ws = data.get("wrap_service")
    pp = data.get("paper_product")
    rp = data.get("ribbon_product")

    if option in ("box_only", "box_and_wrap") and bp:
        bd = bp.get("dimensions") or {}
        box_dims = f"{bd['length']}×{bd['width']}×{bd['height']}" if bd else "—"
        lines.append(
            f"   📦 Коробка: {bp.get('display_name') or bp.get('name', '—')} {box_dims}"
            f" — {format_price(data.get('box_unit_price', 0))} ₽/шт"
            f" [{_format_product_id(bp)}]"
        )

    if option in ("wrap_only", "box_and_wrap") and ws:
        lines.append(
            f"   🎁 Бумага+лента: {get_box_type_display(ws['wrap_type'])} {ws['size']}"
            f" — {format_price(data.get('wrap_unit_price', 0))} ₽/шт"
            f" [{_format_product_id(ws)}]"
        )

    if option != "box_only":
        if pp:
            lines.append(
                f"   📄 Бумага: {pp.get('display_name') or pp['name']}"
                f" [{_format_product_id(pp)}]"
            )
        else:
            lines.append("   📄 Бумага: на усмотрение мастера")

        if rp:
            lines.append(
                f"   🎀 Лента: {rp.get('display_name') or rp['name']}"
                f" [{_format_product_id(rp)}]"
            )
        else:
            lines.append("   🎀 Лента: на усмотрение мастера")

    lines.append("")

    # 10. Итоговая стоимость
    lines.append(f"💰 <b>Итого:</b> {format_price(total_price)} ₽")

    # 11. Пункт выдачи
    if option in ("box_only", "box_and_wrap"):
        lines.append(f"📍 <b>Пункт выдачи:</b> {wh_display}")

    # 12. Время
    lines.append(f"🕐 {now} МСК")

    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=get_operator_keyboard(client_user_id, client_username),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора: %s", e)


async def _notify_operator_custom(
    bot: Bot, user, dims: tuple, quantity: int, order_type: str,
    state: FSMContext | None = None,
) -> None:
    # Сначала пытаемся достать данные клиента из FSM state — они
    # сохраняются в on_gift_name и гарантированно являются реальным
    # клиентом. В user может прилететь bot (если функция вызвана из
    # callback-цепочки, где message.from_user — это сам бот).
    client_user_id = user.id
    client_username = user.username
    if state is not None:
        try:
            data = await state.get_data()
            client_user_id = data.get("telegram_user_id") or user.id
            client_username = data.get("telegram_username") or user.username
        except Exception:
            pass

    username = f"@{client_username}" if client_username else f"ID: {client_user_id}"
    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            f"🔔 Нестандартный заказ ({order_type})\n"
            f"👤 Клиент: {username} (ID: {client_user_id})\n"
            f"📏 Размер подарка: {dims[0]}×{dims[1]}×{dims[2]} см\n"
            f"🔢 Кол-во: {quantity} шт\n"
            f"Стандартные варианты не подошли.",
            reply_markup=get_operator_keyboard(client_user_id, client_username),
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
    await state.update_data(
        telegram_user_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
    )
    await upsert_draft_step(state, callback.from_user, "entering_gift_name")
    await callback.message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await callback.message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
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


# ============================================================
# Универсальные кнопки навигации: «Начать заново» и «Назад»
# Работают на любом шаге заказа.
# ============================================================


@router.callback_query(F.data == "nav_restart")
async def on_nav_restart(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    """Сбрасывает заказ и возвращает клиента к шагу описания подарка."""
    await callback.answer()
    await _hide_buttons(callback)
    # Уведомляем чат отвалившихся, если черновик был
    data = await state.get_data()
    draft_id = data.get("draft_order_id")
    if draft_id:
        from bot.utils.order_persistence import notify_abandoned_now
        await notify_abandoned_now(bot, draft_id, "restart")
    await state.clear()
    await state.set_state(OrderStates.entering_gift_name)
    await state.update_data(
        telegram_user_id=callback.from_user.id,
        telegram_username=callback.from_user.username,
    )
    await upsert_draft_step(state, callback.from_user, "entering_gift_name")
    await callback.message.answer(
        "🔄 Начинаем сначала.\n\nЧто будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await callback.message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
    )


@router.callback_query(F.data == "nav_back")
async def on_nav_back(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    """
    Возвращает клиента на предыдущий шаг. Карту переходов смотри ниже —
    для каждого state есть свой helper, который чистит данные следующих
    шагов и заново отображает нужный экран.
    """
    await callback.answer()
    await _hide_buttons(callback)
    current = await state.get_state()
    msg = callback.message

    if current == OrderStates.asking_tech_box.state:
        await _back_to_gift_name(msg, state)
    elif current == OrderStates.choosing_packaging_type.state:
        await _back_to_gift_name(msg, state)
    elif current == OrderStates.entering_dimensions.state:
        await _back_to_packaging_type(msg, state)
    elif current == OrderStates.entering_quantity.state:
        await _back_to_dimensions(msg, state)
    elif current == OrderStates.choosing_warehouse.state:
        await _back_to_box_design(msg, state, bot)
    elif current == OrderStates.showing_price.state:
        await _back_from_price(msg, state, bot)
    elif current == OrderStates.choosing_recipient.state:
        await _back_to_price(msg, state, bot)
    elif current == OrderStates.choosing_occasion.state:
        await _back_to_recipient(msg, state)
    elif current == OrderStates.choosing_box_design.state:
        await _back_to_quantity(msg, state)
    elif current == OrderStates.choosing_paper.state:
        await _back_to_occasion(msg, state)
    elif current == OrderStates.choosing_ribbon.state:
        await _back_to_paper(msg, state, bot)
    else:
        await msg.answer(
            "Назад из этого шага не предусмотрено. "
            "Если хотите начать сначала — нажмите /start.",
        )


# --- Хелперы для возврата на конкретный шаг ---


async def _back_to_gift_name(message: Message, state: FSMContext) -> None:
    # Чистим всё, что было собрано после описания подарка
    data = await state.get_data()
    preserved = {
        k: data[k] for k in ("telegram_user_id", "telegram_username", "draft_order_id")
        if k in data
    }
    await state.set_data(preserved)
    await state.set_state(OrderStates.entering_gift_name)
    await upsert_draft_step(state, message.from_user, "entering_gift_name")
    await message.answer(
        "↩️ Возвращаемся к описанию подарка.\n\n"
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
    )


async def _back_to_quantity(message: Message, state: FSMContext) -> None:
    # Чистим всё что после выбора количества
    await state.update_data(
        box_pool=None, box_pool_offset=None, box_candidates={},
        box_product=None, box_base_price=None, box_unit_price=None,
        warehouse=None,
        paper_pool=None, paper_pool_offset=None, paper_candidates={},
        paper_product=None, paper_trust_master=None,
        ribbon_pool=None, ribbon_pool_offset=None, ribbon_candidates={},
        ribbon_product=None, ribbon_trust_master=None,
        recipient_gender=None, recipient_display=None,
        occasion=None, occasion_display=None,
        wrap_service=None, wrap_base_price=None, wrap_unit_price=None,
        total_price=None,
    )
    await state.set_state(OrderStates.entering_quantity)
    await upsert_draft_step(state, message.from_user, "entering_quantity")
    await message.answer(
        "↩️ Возвращаемся к вводу количества.\n\n"
        "Сколько подарков упаковать?",
        reply_markup=with_nav(get_quantity_keyboard()),
    )


async def _back_to_packaging_type(message: Message, state: FSMContext) -> None:
    """Возврат к выбору типа упаковки (из ввода размеров)."""
    data = await state.get_data()
    shape = data.get("gift_shape", "regular")
    gift_name = data.get("gift_name", "подарок")
    # Чистим всё что после выбора типа упаковки
    await state.update_data(
        dimensions=None, quantity=None,
        box_pool=None, box_pool_offset=None, box_candidates={},
        box_product=None, box_base_price=None, box_unit_price=None,
        warehouse=None,
        wrap_service=None, wrap_base_price=None, wrap_unit_price=None,
        total_price=None,
    )
    kb = (
        get_packaging_type_keyboard_regular() if shape == "regular"
        else get_packaging_type_keyboard_irregular()
    )
    await state.set_state(OrderStates.choosing_packaging_type)
    await upsert_draft_step(state, message.from_user, "choosing_packaging_type")
    await message.answer(
        f"↩️ Выберите способ упаковки для «{gift_name}»:",
        reply_markup=with_nav(kb),
    )


async def _back_to_dimensions(message: Message, state: FSMContext) -> None:
    """Возврат к вводу размеров (из ввода количества)."""
    await state.update_data(
        dimensions=None, quantity=None,
        box_pool=None, box_pool_offset=None, box_candidates={},
        box_product=None, box_base_price=None, box_unit_price=None,
        warehouse=None,
        wrap_service=None, wrap_base_price=None, wrap_unit_price=None,
        total_price=None,
    )
    await state.set_state(OrderStates.entering_dimensions)
    await upsert_draft_step(state, message.from_user, "entering_dimensions")
    await message.answer(
        "↩️ Введите три размера подарка в сантиметрах — длину, ширину и высоту.\n\n"
        "Пример: <code>30 20 15</code>",
        parse_mode="HTML",
    )
    await message.answer(
        "Если ошиблись — кнопки ниже:",
        reply_markup=nav_only_keyboard(),
    )


async def _back_to_box_design(message: Message, state: FSMContext, bot: Bot) -> None:
    # Чистим выбор склада / коробки / всё что после
    await state.update_data(
        warehouse=None, box_product=None,
        box_base_price=None, box_unit_price=None,
        box_pool_offset=0,  # начнём показ галереи заново с первой страницы
        box_candidates={},
        paper_pool=None, paper_pool_offset=None, paper_candidates={},
        paper_product=None, paper_trust_master=None,
        ribbon_pool=None, ribbon_pool_offset=None, ribbon_candidates={},
        ribbon_product=None, ribbon_trust_master=None,
        recipient_gender=None, recipient_display=None,
        occasion=None, occasion_display=None,
        wrap_service=None, wrap_base_price=None, wrap_unit_price=None,
        total_price=None,
    )
    await message.answer("↩️ Возвращаемся к выбору дизайна коробки...")
    await _show_box_page(message, state, bot)


async def _back_from_price(message: Message, state: FSMContext, bot: Bot) -> None:
    """От showing_price: для wrap_only → entering_quantity,
    для box_only/box_and_wrap → choosing_box_design."""
    data = await state.get_data()
    option = data.get("packaging_option")
    if option == "wrap_only":
        await _back_to_quantity(message, state)
    else:
        await _back_to_box_design(message, state, bot)


async def _back_to_price(message: Message, state: FSMContext, bot: Bot) -> None:
    """От choosing_recipient → showing_price (пересчитываем и показываем заново)."""
    await state.update_data(
        recipient_gender=None, recipient_display=None,
        occasion=None, occasion_display=None,
        paper_product=None, paper_trust_master=None,
        ribbon_product=None, ribbon_trust_master=None,
    )
    data = await state.get_data()
    option = data.get("packaging_option")
    await message.answer("↩️ Возвращаемся к расчёту цены...")
    if option == "wrap_only":
        # Заново вычислим wrap и покажем цену
        await _handle_wrap_only(message, state, bot)
    else:
        await _show_box_price(message, state)


async def _back_to_recipient(message: Message, state: FSMContext) -> None:
    await state.update_data(
        occasion=None, occasion_display=None,
        paper_product=None, paper_trust_master=None,
        ribbon_product=None, ribbon_trust_master=None,
    )
    await state.set_state(OrderStates.choosing_recipient)
    await upsert_draft_step(state, message.from_user, "choosing_recipient")
    await message.answer(
        "↩️ <b>Для кого подарок?</b>\n"
        "Это поможет мастеру подобрать подходящий дизайн упаковки",
        parse_mode="HTML",
        reply_markup=with_nav(get_recipient_keyboard()),
    )


async def _back_to_occasion(message: Message, state: FSMContext) -> None:
    await state.update_data(
        paper_pool=None, paper_pool_offset=None, paper_candidates={},
        paper_product=None, paper_trust_master=None,
        ribbon_pool=None, ribbon_pool_offset=None, ribbon_candidates={},
        ribbon_product=None, ribbon_trust_master=None,
    )
    await state.set_state(OrderStates.choosing_occasion)
    await upsert_draft_step(state, message.from_user, "choosing_occasion")
    await message.answer(
        "↩️ <b>Какой повод?</b>",
        parse_mode="HTML",
        reply_markup=with_nav(get_occasion_keyboard()),
    )


async def _back_to_paper(message: Message, state: FSMContext, bot: Bot) -> None:
    # Чистим выбор ленты и сбрасываем выбранную бумагу
    await state.update_data(
        paper_product=None, paper_trust_master=None,
        paper_pool_offset=0, paper_candidates={},  # перезагрузим галерею
        ribbon_pool=None, ribbon_pool_offset=None, ribbon_candidates={},
        ribbon_product=None, ribbon_trust_master=None,
    )
    # ВАЖНО: state сначала, иначе клик по бумаге попадёт в stale-fallback
    await state.set_state(OrderStates.choosing_paper)
    await message.answer("↩️ Возвращаемся к выбору бумаги...")
    await _show_papers(message, state, bot, first_page=True)


# ============================================================
# Fallback на устаревшие кнопки шагов
# Срабатывает, если клиент скроллит вверх и жмёт кнопку
# с предыдущего шага (например, после «Назад» или «Начать заново»).
# Все state-specific хендлеры выше уже отработали — если callback
# дошёл сюда с одним из шаговых префиксов, значит state не совпал.
# ============================================================


@router.callback_query(
    F.data.regexp(r"^(paper|ribbon|box|recipient|occasion|warehouse|tech|packaging|quantity|design)_")
)
async def on_stale_step_button(callback: CallbackQuery, state: FSMContext) -> None:
    """Клиент нажал кнопку с пройденного шага — показываем подсказку."""
    await callback.answer(
        "⚠️ Эта кнопка с предыдущего шага. "
        "Используйте кнопки актуального шага внизу чата.",
        show_alert=True,
    )
    await _hide_buttons(callback)
