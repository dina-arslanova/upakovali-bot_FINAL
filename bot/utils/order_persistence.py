"""Отслеживание клиентов, которые начали заказ, но не подтвердили.

Логика:
1. На каждом шаге, начиная с просмотра дизайнов (коробки / бумага / лента),
   вызывается `upsert_draft_step` — создаёт или обновляет запись Order
   со статусом collecting и текущим шагом FSM.
2. Если клиент дошёл до confirming_order и нажал «Да, оформить» — статус
   обновляется на confirmed (никаких уведомлений в чат отвалившихся).
3. Если клиент нажал /cancel или /start посреди flow — `notify_abandoned_now`
   отправляет уведомление мгновенно (reason=cancel/restart).
4. Если клиент молчит до конца дня (≥ 22:00 МСК) — фоновая задача
   `scan_abandoned` сканирует БД и шлёт уведомления (reason=timeout).
5. Каждый incident — отдельный (новый order_id = новое уведомление).
   Дедуп внутри одного incident-а через `notified_abandoned=True`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from bot.config import settings
from db.models import Order, OrderStatus

logger = logging.getLogger(__name__)

# Шаги, по которым трекаем отвалившихся.
#  - "started"             — только нажал /start, дальше ничего не сделал
#  - entering_gift_name..  — начал заказ, но застрял на одном из шагов
#  - choosing_box_design.. — дошёл до показа дизайнов (раньше трекали только их)
TRACKED_STEPS: set[str] = {
    "started",
    "entering_gift_name",
    "asking_tech_box",
    "choosing_packaging_type",
    "entering_dimensions",
    "entering_quantity",
    "choosing_box_design",
    "choosing_warehouse",
    "showing_price",
    "choosing_recipient",
    "choosing_occasion",
    "choosing_paper",
    "choosing_ribbon",
    "confirming_order",
    "awaiting_contact_info",
}

# Шаги, которые считаются «открыл бот, но никак не провзаимодействовал».
EARLY_DROP_STEPS: set[str] = {"started"}

# Человекочитаемое описание шага для уведомления оператору.
STEP_DISPLAY: dict[str, str] = {
    "started":                "0. Только открыл бот (нажал /start)",
    "entering_gift_name":     "1. Не описал подарок",
    "asking_tech_box":        "1.5. Не ответил, в коробке ли техника",
    "choosing_packaging_type": "2. Не выбрал тип упаковки",
    "entering_dimensions":    "3а. Не ввёл размеры подарка",
    "entering_quantity":      "3б. Не ввёл количество",
    "choosing_box_design":    "4. Выбор дизайна коробки",
    "choosing_warehouse":     "4.5. Выбор склада",
    "showing_price":          "5. Просмотр цены",
    "choosing_recipient":     "6а. Выбор получателя",
    "choosing_occasion":      "6б. Выбор повода",
    "choosing_paper":         "6в. Выбор дизайна бумаги",
    "choosing_ribbon":        "6г. Выбор дизайна ленты",
    "confirming_order":       "7. Подтверждение (не нажал «оформить»)",
    "awaiting_contact_info":  "7.5. Не оставил контакт (нет @username)",
}

# Сканер запускается каждые 2 минуты и шлёт уведомление, если клиент молчит
# больше ABANDON_TIMEOUT_MIN минут после последней активности.
# Максимальная задержка уведомления = ABANDON_TIMEOUT_MIN + SCAN_INTERVAL_SEC/60.
ABANDON_TIMEOUT_MIN = 5
SCAN_INTERVAL_SEC = 2 * 60

REASON_DISPLAY: dict[str, str] = {
    "timeout": f"⏱ Бездействует > {ABANDON_TIMEOUT_MIN} мин",
    "cancel":  "❌ Нажал /cancel",
    "restart": "🔄 Начал новый /start посреди заказа",
}

# Перевод значений из БД в человекочитаемый русский — как на кнопках в боте.
PACKAGING_OPTION_RU: dict[str, str] = {
    "wrap_only":    "Бумага + лента",
    "box_only":     "Коробка",
    "box_and_wrap": "Коробка + бумага + лента",
}

RECIPIENT_GENDER_RU: dict[str, str] = {
    "male":   "Мужчине",
    "female": "Девушке",
    "child":  "Ребёнку",
}

WAREHOUSE_RU: dict[str, str] = {
    "taganka":      "Таганка",
    "plyushchikha": "Плющиха",
    "any":          "Любой",
}


def _msk_now() -> datetime:
    """Текущее время в МСК (UTC+3)."""
    return datetime.now(timezone(timedelta(hours=3)))


async def bump_activity(draft_order_id_str: str | None) -> None:
    """
    Обновляет last_activity_at у существующего черновика, не меняя его шаг.
    Используется middleware-ом на каждое сообщение/клик клиента — чтобы пока
    клиент что-то делает (даже если FSM-state не меняется, например пишет
    нераспознанные размеры) скан не пометил его как «отвалившегося».
    Дешёвый UPDATE по PK.
    """
    if settings.ABANDONED_CHAT_ID is None or not draft_order_id_str:
        return
    from db.session import async_session
    try:
        async with async_session() as session:
            await session.execute(
                update(Order).where(Order.id == uuid.UUID(draft_order_id_str)).values(
                    last_activity_at=_msk_now()
                )
            )
            await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.debug("[draft] bump_activity ошибка: %s", e)


async def upsert_draft_step(
    state: FSMContext,
    user,
    step: str,
) -> uuid.UUID | None:
    """
    Создаёт/обновляет черновик заказа в БД (своя сессия, чтобы не конфликтовать
    с сессией текущего хендлера).

    Вызывается на каждом ключевом шаге FSM (см. TRACKED_STEPS). Если шаг
    не в списке — функция ничего не делает (например, для entering_gift_name).

    Возвращает order_id или None если фича отключена / шаг не отслеживается.
    """
    if settings.ABANDONED_CHAT_ID is None:
        return None
    if step not in TRACKED_STEPS:
        return None

    # Импорт здесь, чтобы избежать циклической зависимости при старте.
    from db.session import async_session

    try:
        data = await state.get_data()
        order_id_str = data.get("draft_order_id")
        now = _msk_now()
        dims = data.get("dimensions") or [None, None, None]
        box_product = data.get("box_product") or {}

        # Используем сохранённые в FSM user_id/username (см. on_gift_name),
        # потому что callback.from_user может быть от оператора.
        user_id = data.get("telegram_user_id") or user.id
        username = data.get("telegram_username") or user.username

        common_fields = {
            "last_step":         step,
            "last_activity_at":  now,
            "gift_name":         data.get("gift_name"),
            "gift_shape":        data.get("gift_shape"),
            "gift_length_cm":    dims[0],
            "gift_width_cm":     dims[1],
            "gift_height_cm":    dims[2],
            "quantity":          data.get("quantity"),
            "packaging_option":  data.get("packaging_option"),
            "selected_box_code": box_product.get("uid"),
            "selected_box_name": box_product.get("name"),
            "box_design":        box_product.get("name"),
            "warehouse":         data.get("warehouse"),
            "price_retail":      data.get("box_base_price") or data.get("wrap_base_price"),
            "recipient_gender":  data.get("recipient_gender"),
            "occasion":          data.get("occasion"),
            "selected_paper":    (data.get("paper_product") or {}).get("uid"),
            "selected_ribbon":   (data.get("ribbon_product") or {}).get("uid"),
        }

        async with async_session() as session:
            if not order_id_str:
                order = Order(
                    telegram_user_id=user_id,
                    telegram_username=username,
                    status=OrderStatus.COLLECTING,
                    **common_fields,
                )
                session.add(order)
                await session.flush()
                await state.update_data(draft_order_id=str(order.id))
                await session.commit()
                logger.info(
                    "[draft] создан id=%s user=%s step=%s",
                    order.id, user_id, step,
                )
                return order.id

            order_id = uuid.UUID(order_id_str)
            await session.execute(
                update(Order).where(Order.id == order_id).values(**common_fields)
            )
            await session.commit()
            logger.debug("[draft] обновлён id=%s step=%s", order_id, step)
            return order_id
    except Exception as e:  # noqa: BLE001
        logger.error("[draft] upsert ошибка: %s", e)
        return None


async def notify_abandoned_now(
    bot: Bot,
    draft_order_id_str: str | None,
    reason: str,
) -> None:
    """
    Мгновенное уведомление: вызывается из /cancel и /start, если у клиента
    был активный черновик с трекаемым шагом. Создаёт свою сессию.
    """
    if settings.ABANDONED_CHAT_ID is None or not draft_order_id_str:
        return

    from db.session import async_session

    try:
        order_id = uuid.UUID(draft_order_id_str)
        async with async_session() as session:
            result = await session.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order or order.notified_abandoned or order.status != OrderStatus.COLLECTING:
                return
            if order.last_step not in TRACKED_STEPS:
                return
            await _send_abandoned_notification(bot, order, reason)
            await session.execute(
                update(Order).where(Order.id == order_id).values(
                    notified_abandoned=True, abandon_reason=reason,
                )
            )
            await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.error("[abandoned] notify_now ошибка: %s", e)


async def mark_draft_confirmed_now(draft_order_id_str: str | None) -> None:
    """Помечает черновик как confirmed (после нажатия «Да, оформить»)."""
    if not draft_order_id_str:
        return

    from db.session import async_session

    try:
        async with async_session() as session:
            await session.execute(
                update(Order).where(Order.id == uuid.UUID(draft_order_id_str)).values(
                    status=OrderStatus.CONFIRMED,
                    notified_abandoned=True,
                )
            )
            await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.error("[draft] mark_confirmed ошибка: %s", e)


async def _send_abandoned_notification(bot: Bot, order: Order, reason: str) -> None:
    """
    Формирует и отправляет уведомление в чат отвалившихся.

    Две формы уведомления:
      - "early-drop" (шаг in EARLY_DROP_STEPS) — клиент только открыл бот,
        ни сообщений, ни кликов. Короткое уведомление без полей заказа.
      - "mid-funnel" (любой другой шаг) — клиент что-то нажимал/писал.
        Полное саммари накопленных данных.
    """
    username = (
        f"@{order.telegram_username}" if order.telegram_username
        else "без юзернейма"
    )
    last_active = (
        order.last_activity_at.astimezone(timezone(timedelta(hours=3)))
        .strftime("%H:%M %d.%m.%Y")
        if order.last_activity_at else "—"
    )
    step_display = STEP_DISPLAY.get(order.last_step or "", order.last_step or "—")

    if order.last_step in EARLY_DROP_STEPS:
        # Короткое уведомление: ничего не накоплено
        title = "🚪 <b>Клиент отвалился (даже не начал заказ)</b>"
        lines = [
            title,
            f"📊 Причина: {REASON_DISPLAY.get(reason, reason)}",
            "",
            f"👤 <b>Клиент:</b> {username} (ID: {order.telegram_user_id})",
        ]
        if not order.telegram_username:
            lines.append(f"   ⚠️ Без @username")
        lines += [
            f"📍 <b>Стадия:</b> {step_display}",
            "",
            f"🕐 <b>Последняя активность:</b> {last_active} МСК",
        ]
    else:
        # Полное саммари: всё, что клиент успел заполнить
        dims = "—"
        if order.gift_length_cm and order.gift_width_cm and order.gift_height_cm:
            dims = (
                f"{int(order.gift_length_cm)}×"
                f"{int(order.gift_width_cm)}×"
                f"{int(order.gift_height_cm)} см"
            )
        packaging_ru = PACKAGING_OPTION_RU.get(
            order.packaging_option or "", order.packaging_option or "—"
        )

        lines = [
            f"🚪 <b>Клиент отвалился</b>",
            f"📊 Причина: {REASON_DISPLAY.get(reason, reason)}",
            "",
            f"👤 <b>Клиент:</b> {username} (ID: {order.telegram_user_id})",
        ]
        if not order.telegram_username and order.manual_contact:
            lines.append(f"   📞 Контакт от клиента: <b>{order.manual_contact}</b>")
        elif not order.telegram_username:
            lines.append(f"   ⚠️ Без @username")
        lines += [
            f"📍 <b>Остановился на:</b> {step_display}",
            "",
            f"🎁 <b>Подарок:</b> {order.gift_name or '—'}",
            f"📏 <b>Размеры:</b> {dims}",
            f"🔢 <b>Количество:</b> {order.quantity or '—'}",
            f"📦 <b>Тип упаковки:</b> {packaging_ru}",
        ]
        if order.selected_box_name:
            lines.append(f"   📦 Коробка: {order.selected_box_name}")
        if order.warehouse:
            wh = WAREHOUSE_RU.get(order.warehouse, order.warehouse)
            lines.append(f"   📍 Пункт выдачи: {wh}")
        if order.price_retail:
            lines.append(f"💰 <b>Показанная цена:</b> {order.price_retail:.0f} ₽")
        if order.recipient_gender:
            recipient_ru = RECIPIENT_GENDER_RU.get(
                order.recipient_gender, order.recipient_gender
            )
            lines.append(f"🧑 <b>Получатель:</b> {recipient_ru}")
        if order.occasion:
            lines.append(f"🎉 <b>Повод:</b> {order.occasion}")
        if order.selected_paper:
            lines.append(f"📄 Бумага: {order.selected_paper}")
        if order.selected_ribbon:
            lines.append(f"🎀 Лента: {order.selected_ribbon}")
        lines.append("")
        lines.append(f"🕐 <b>Последняя активность:</b> {last_active} МСК")

    # Кнопка «Написать клиенту» — только если есть @username.
    # Без username Telegram отклоняет всё сообщение из-за невалидной кнопки.
    if order.telegram_username:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="💬 Написать клиенту",
                url=f"https://t.me/{order.telegram_username}",
            )
        ]])
    else:
        kb = None

    try:
        await bot.send_message(
            settings.ABANDONED_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=kb,
        )
        logger.info(
            "[abandoned] уведомление отправлено: order=%s user=%s reason=%s step=%s",
            order.id, order.telegram_user_id, reason, order.last_step,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("[abandoned] не удалось отправить уведомление: %s", e)


async def scan_abandoned_loop(
    bot: Bot, session_factory: async_sessionmaker
) -> None:
    """
    Фоновая задача: каждые SCAN_INTERVAL_SEC сканирует БД на предмет
    черновиков, по которым нужно отправить уведомление.

    Условие отвала: last_activity_at старше ABANDON_TIMEOUT_MIN минут.
    """
    import asyncio

    if settings.ABANDONED_CHAT_ID is None:
        logger.info("[abandoned-scan] ABANDONED_CHAT_ID не задан — сканер не запущен")
        return

    logger.info(
        "[abandoned-scan] запущен (интервал %d мин, тайм-аут %d мин)",
        SCAN_INTERVAL_SEC // 60, ABANDON_TIMEOUT_MIN,
    )

    while True:
        try:
            await asyncio.sleep(SCAN_INTERVAL_SEC)
            await _scan_once(bot, session_factory)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("[abandoned-scan] ошибка: %s", e)


async def _scan_once(bot: Bot, session_factory: async_sessionmaker) -> None:
    """Один проход сканера: находит и уведомляет об отвалившихся."""
    now = _msk_now()
    cutoff = now - timedelta(minutes=ABANDON_TIMEOUT_MIN)

    async with session_factory() as session:
        stmt = (
            select(Order)
            .where(
                Order.status == OrderStatus.COLLECTING,
                Order.notified_abandoned.is_(False),
                Order.last_step.in_(list(TRACKED_STEPS)),
                Order.last_activity_at.is_not(None),
                Order.last_activity_at < cutoff,
            )
        )
        result = await session.execute(stmt)
        orders = result.scalars().all()
        if not orders:
            return

        for order in orders:
            await _send_abandoned_notification(bot, order, "timeout")
            await session.execute(
                update(Order).where(Order.id == order.id).values(
                    notified_abandoned=True, abandon_reason="timeout",
                )
            )

        await session.commit()
        logger.info("[abandoned-scan] отправлено уведомлений: %d", len(orders))
