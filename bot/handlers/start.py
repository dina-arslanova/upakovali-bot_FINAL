"""Хендлеры команд /start, /help, /cancel, /status, /order."""

import json
import logging

from aiogram import Bot, Router, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from bot.config import settings
from bot.keyboards.reply import get_start_keyboard
from bot.states.order import OrderStates
from bot.utils.moysklad import moysklad_client

logger = logging.getLogger(__name__)

router = Router(name="start")


@router.message(Command("chatid"))
async def cmd_chatid(message: Message) -> None:
    """Команда /chatid — показывает ID текущего чата (для настройки OPERATOR_CHAT_ID)."""
    await message.answer(
        f"Chat ID: <code>{message.chat.id}</code>\n"
        f"Тип: {message.chat.type}",
        parse_mode="HTML",
    )


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    """Команда /start — приветствие и главное меню."""
    await state.clear()
    await message.answer(
        "Привет! 👋 Я помогу рассчитать стоимость упаковки вашего подарка "
        "и подобрать подходящую коробку. Давайте начнём!",
        reply_markup=get_start_keyboard(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    """Команда /help — справка об услугах."""
    await message.answer(
        "📋 <b>Упаковали Онлайн</b> — профессиональная упаковка подарков в Москве.\n\n"
        "🏠 Мастерские:\n"
        "• Таганка — ул. Таганская 25-27, ТРЦ Европа, 1 этаж\n"
        "• Плющиха — ул. Плющиха 42\n\n"
        "🕐 Режим работы: ежедневно с 10:00 до 20:00\n"
        "📞 Телефон: +7 (495) 005-03-13\n\n"
        "📦 Услуги:\n"
        "• Упаковка в коробки (цены зависят от размера)\n"
        "• Упаковка в бумагу + лента\n"
        "• Корпоративная упаковка (от 30 шт — скидки)\n"
        "• Доставка курьером (+2 000 руб)\n\n"
        "Нажмите /start чтобы рассчитать стоимость упаковки.",
        parse_mode="HTML",
    )


@router.message(Command("order"))
async def cmd_order(message: Message, state: FSMContext) -> None:
    """Команда /order — начать новый заказ."""
    await state.clear()
    await state.set_state(OrderStates.entering_gift_name)
    await message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """Команда /cancel — отменить текущий заказ."""
    current_state = await state.get_state()
    if current_state is None:
        await message.answer(
            "Нет активного заказа для отмены.",
            reply_markup=get_start_keyboard(),
        )
        return

    await state.clear()
    await message.answer(
        "❌ Заказ отменён. Нажмите /start чтобы начать заново.",
        reply_markup=get_start_keyboard(),
    )


@router.message(Command("status"))
async def cmd_status(message: Message, state: FSMContext) -> None:
    """Команда /status — текущее состояние заказа."""
    current_state = await state.get_state()
    if current_state is None:
        await message.answer("У вас нет активного заказа. Нажмите /start чтобы начать.")
        return

    data = await state.get_data()
    state_names = {
        OrderStates.entering_gift_name.state: "Описание подарка",
        OrderStates.choosing_packaging_type.state: "Выбор типа упаковки",
        OrderStates.entering_dimensions.state: "Ввод размеров подарка",
        OrderStates.entering_quantity.state: "Ввод количества",
        OrderStates.choosing_box_design.state: "Выбор дизайна коробки",
        OrderStates.choosing_warehouse.state: "Выбор склада",
        OrderStates.showing_price.state: "Расчёт стоимости",
        OrderStates.choosing_recipient.state: "Получатель",
        OrderStates.choosing_occasion.state: "Выбор повода",
        OrderStates.confirming_order.state: "Подтверждение заказа",
        OrderStates.free_chat.state: "Свободный диалог",
    }

    step_name = state_names.get(current_state, current_state)
    info = f"📋 <b>Текущий шаг:</b> {step_name}\n"

    if data.get("gift_name"):
        info += f"🎁 Подарок: {data['gift_name']}\n"
    if data.get("packaging_option"):
        from bot.handlers.order_flow import PACKAGING_OPTION_DISPLAY
        info += f"📦 Тип: {PACKAGING_OPTION_DISPLAY.get(data['packaging_option'], data['packaging_option'])}\n"
    if data.get("dimensions"):
        dims = data["dimensions"]
        info += f"📏 Размеры: {dims[0]}×{dims[1]}×{dims[2]} см\n"
    if data.get("quantity"):
        info += f"🔢 Количество: {data['quantity']} шт\n"

    await message.answer(info, parse_mode="HTML")


# --- Обработка кнопок главного меню ---

@router.message(F.text == "📦 Рассчитать упаковку")
async def start_order_flow(message: Message, state: FSMContext) -> None:
    """Кнопка «Рассчитать упаковку» из главного меню."""
    await state.set_state(OrderStates.entering_gift_name)
    await message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )


@router.message(Command("test_notify"))
async def cmd_test_notify(message: Message, bot: Bot) -> None:
    """Команда /test_notify — тестовая отправка уведомления оператору."""
    chat_id = settings.OPERATOR_CHAT_ID
    logger.info("[test_notify] Попытка отправки в chat_id=%s", chat_id)
    try:
        await bot.send_message(
            chat_id,
            f"🔔 Тестовое уведомление\nОтправлено из бота пользователем {message.from_user.id}",
        )
        await message.answer(f"✅ Уведомление отправлено в chat_id={chat_id}")
        logger.info("[test_notify] Успешно отправлено в chat_id=%s", chat_id)
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")
        logger.error("[test_notify] Ошибка отправки в chat_id=%s: %s", chat_id, e)


@router.message(F.text == "❓ Задать вопрос")
async def start_free_chat(message: Message, state: FSMContext) -> None:
    """Кнопка «Задать вопрос» — переход в режим GPT."""
    await state.set_state(OrderStates.free_chat)
    await message.answer(
        "Задайте ваш вопрос, и я постараюсь помочь! 😊\n"
        "Чтобы вернуться к расчёту упаковки, нажмите /order"
    )


@router.message(Command("refresh_catalog"))
async def cmd_refresh_catalog(message: Message) -> None:
    """Сбрасывает все кеши МС и показывает свежий прайс услуг."""
    moysklad_client.clear_cache()
    try:
        summary = await moysklad_client.dump_wrap_services_for_operator()
    except Exception as e:
        summary = f"(не удалось получить прайс: {e})"
    await message.answer(
        "🔄 Кеш сброшен. Следующий запрос в бота подтянет свежие товары "
        "и цены из Мой склад.\n\n" + summary,
        parse_mode="HTML",
    )


@router.message(Command("debug_stock"))
async def cmd_debug_stock(
    message: Message, bot: Bot, command: CommandObject
) -> None:
    """Диагностическая команда (только для администратора): дампит сырой JSON
    ответов Мой склад в чат оператора, чтобы понять реальную структуру полей.

    Использование: /debug_stock [article]
    Если артикул передан — фильтры применяются к нему, иначе берутся первые строки.
    """
    if message.from_user.id != settings.OPERATOR_CHAT_ID and message.chat.id != settings.OPERATOR_CHAT_ID:
        return

    article = (command.args or "").strip() or None
    await message.answer(
        f"🔍 Собираю дамп структуры API Мой склад"
        + (f" для артикула {article}" if article else "")
        + "…"
    )

    try:
        dump = await moysklad_client.debug_raw_responses(article)
    except Exception as e:
        await message.answer(f"❌ Ошибка запроса: {e}")
        return

    for key in ("product", "stock_all", "stock_bystore"):
        payload = dump.get(key, {})
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        header = f"📄 <b>{key}</b>"
        # Telegram ограничивает сообщение ~4096 символами
        chunk_size = 3500
        chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)] or [""]
        for idx, chunk in enumerate(chunks):
            prefix = header + (f" (часть {idx + 1}/{len(chunks)})" if len(chunks) > 1 else "")
            try:
                await bot.send_message(
                    settings.OPERATOR_CHAT_ID,
                    f"{prefix}\n<pre>{chunk}</pre>",
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.error("[debug_stock] Не удалось отправить %s: %s", key, e)

    await message.answer("✅ Дамп отправлен в чат оператора")
