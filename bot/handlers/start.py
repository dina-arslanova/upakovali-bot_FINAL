"""Хендлеры команд /start, /help, /cancel, /status, /order, /specialist."""

import json
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Router, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import settings
from bot.keyboards.reply import (
    get_operator_keyboard,
    get_start_keyboard,
    nav_only_keyboard,
)
from bot.states.order import OrderStates
from bot.utils.moysklad import moysklad_client
from bot.utils.order_persistence import notify_abandoned_now, upsert_draft_step

MSK_TZ = timezone(timedelta(hours=3))
SPECIALIST_BUTTON_TEXT = "👨‍💼 Связаться со специалистом"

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
async def cmd_start(message: Message, state: FSMContext, bot: Bot) -> None:
    """Команда /start — приветствие и главное меню."""
    # Если у клиента был активный черновик — уведомляем об отвале
    data = await state.get_data()
    draft_id = data.get("draft_order_id")
    if draft_id:
        await notify_abandoned_now(bot, draft_id, "restart")
    await state.clear()
    kb = get_start_keyboard()
    # Диагностика: если кто-то сообщил что у него не видна кнопка
    # «Связаться со специалистом» — эта строка в логах покажет, что
    # именно шлёт ЭТОТ процесс бота (пригодится, чтобы отличить «бот
    # не перезапущен» от настоящего бага клавиатуры).
    logger.info(
        "[keyboard] /start → %s",
        [b.text for row in kb.keyboard for b in row],
    )
    await message.answer(
        "Привет! 👋 Я помогу рассчитать стоимость упаковки вашего подарка "
        "и подобрать подходящую коробку. Давайте начнём!",
        reply_markup=kb,
    )
    # Сохраняем user_id/username сразу, чтобы upsert_draft_step мог
    # их использовать (обычно их кладёт on_gift_name, но «started»-черновик
    # создаётся раньше).
    await state.update_data(
        telegram_user_id=message.from_user.id,
        telegram_username=message.from_user.username,
    )
    # Трекаем как "только открыл бот". Если клиент сразу нажмёт
    # «Рассчитать упаковку», upsert обновит шаг на entering_gift_name.
    await upsert_draft_step(state, message.from_user, "started")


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
    await state.update_data(
        telegram_user_id=message.from_user.id,
        telegram_username=message.from_user.username,
    )
    await upsert_draft_step(state, message.from_user, "entering_gift_name")
    await message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, bot: Bot) -> None:
    """Команда /cancel — отменить текущий заказ."""
    current_state = await state.get_state()
    if current_state is None:
        await message.answer(
            "Нет активного заказа для отмены.",
            reply_markup=get_start_keyboard(),
        )
        return

    # Уведомляем об отвале, если клиент уже выбирал дизайны
    data = await state.get_data()
    draft_id = data.get("draft_order_id")
    if draft_id:
        await notify_abandoned_now(bot, draft_id, "cancel")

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
    user = message.from_user
    name = user.first_name if user and user.first_name else None
    greeting = f"Привет, {name}! 👋" if name else "Привет! 👋"
    await message.answer(
        f"{greeting} Отлично, давайте рассчитаем стоимость упаковки вашего подарка 🎁"
    )
    await state.set_state(OrderStates.entering_gift_name)
    await state.update_data(
        telegram_user_id=message.from_user.id,
        telegram_username=message.from_user.username,
    )
    await upsert_draft_step(state, message.from_user, "entering_gift_name")
    await message.answer(
        "Что будем упаковывать? Опишите подарок — "
        'например, "айфон", "шампанское + конфеты", "блендер"'
    )
    await message.answer(
        "Если хотите начать заново:",
        reply_markup=nav_only_keyboard(allow_back=False),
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


# --- Связь со специалистом ---
# /specialist и кнопка «👨‍💼 Связаться со специалистом» доступны в любой момент:
# команда — без фильтра по состоянию, поэтому перекрывает state-specific
# хендлеры order_flow (start.router подключается раньше order_flow.router).


async def _notify_operator_specialist_request(
    bot: Bot, user, state: FSMContext, *, during_order: bool,
) -> None:
    now = datetime.now(MSK_TZ).strftime("%Y-%m-%d %H:%M")
    username = f"@{user.username}" if user.username else f"ID: {user.id}"

    if during_order:
        data = await state.get_data()
        lines = [
            "🔔 <b>ЗАПРОС СПЕЦИАЛИСТА В ПРОЦЕССЕ ЗАКАЗА</b>",
            f"👤 Клиент: {username} (ID: {user.id})",
        ]
        if data.get("gift_name"):
            lines.append(f"🎁 Подарок: {data['gift_name']}")
        if data.get("packaging_option"):
            # Избегаем циклического импорта: тянем словарь локально.
            from bot.handlers.order_flow import PACKAGING_OPTION_DISPLAY
            opt = data["packaging_option"]
            lines.append(
                f"📦 Упаковка: {PACKAGING_OPTION_DISPLAY.get(opt, opt)}"
            )
        if data.get("dimensions"):
            d = data["dimensions"]
            lines.append(f"📏 Размеры: {d[0]}×{d[1]}×{d[2]} см")
        if data.get("quantity"):
            lines.append(f"🔢 Количество: {data['quantity']} шт")
        lines.append("💬 Клиент прервал заказ для связи со специалистом")
        lines.append(f"🕐 {now} МСК")
    else:
        lines = [
            "🔔 <b>ЗАПРОС СПЕЦИАЛИСТА</b>",
            "",
            f"👤 Клиент: {username} (ID: {user.id})",
            "💬 Клиент хочет связаться со специалистом",
            f"🕐 {now} МСК",
        ]

    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=get_operator_keyboard(user.id, user.username),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора о запросе специалиста: %s", e)


async def notify_operator_with_question(
    bot: Bot, user, recent_questions: list[str],
) -> None:
    """
    Уведомление оператора о клиенте, который задал вопрос в свободном чате
    и нажал «Связаться со специалистом». В отличие от обычного
    /specialist — содержит контекст: последние сообщения клиента.
    """
    now = datetime.now(MSK_TZ).strftime("%Y-%m-%d %H:%M")
    username = f"@{user.username}" if user.username else f"ID: {user.id}"

    lines = [
        "🔔 <b>ЗАПРОС ПО ТОВАРАМ / СВОБОДНЫЙ ВОПРОС</b>",
        "",
        f"👤 Клиент: {username} (ID: {user.id})",
    ]
    if not user.username:
        lines.append("   ⚠️ Без @username")
    lines.append("")
    if recent_questions:
        lines.append("💬 <b>Последние вопросы клиента:</b>")
        for i, q in enumerate(recent_questions, 1):
            lines.append(f"   {i}. {q}")
    else:
        lines.append("💬 Клиент нажал «Связаться со специалистом» (без вопросов)")
    lines.append("")
    lines.append(f"🕐 {now} МСК")

    try:
        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=get_operator_keyboard(user.id, user.username),
        )
    except Exception as e:
        logger.error("Не удалось уведомить оператора о вопросе клиента: %s", e)


def _specialist_resume_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🔄 Вернуться к заказу", callback_data="specialist_resume",
        )],
        [InlineKeyboardButton(
            text="🏠 Главное меню", callback_data="specialist_home",
        )],
    ])


async def _handle_specialist_request(
    message: Message, state: FSMContext, bot: Bot,
) -> None:
    current_state = await state.get_state()
    during_order = current_state is not None

    await _notify_operator_specialist_request(
        bot, message.from_user, state, during_order=during_order,
    )

    if during_order:
        await message.answer(
            "👨‍💼 Передаю вас специалисту! Он свяжется с вами в ближайшее время.\n\n"
            "Мы работаем с 10:00 до 20:00 ежедневно.\n\n"
            "Если хотите продолжить оформление заказа — нажмите /start",
            reply_markup=_specialist_resume_keyboard(),
        )
    else:
        await message.answer(
            "👨‍💼 Отлично! Наш специалист свяжется с вами в ближайшее время.\n\n"
            "Мы работаем с 10:00 до 20:00 ежедневно.\n\n"
            "Если хотите продолжить оформление заказа — нажмите /start"
        )


@router.message(Command("specialist"))
async def cmd_specialist(message: Message, state: FSMContext, bot: Bot) -> None:
    """Связь со специалистом — работает из любого состояния FSM."""
    await _handle_specialist_request(message, state, bot)


@router.message(F.text == SPECIALIST_BUTTON_TEXT)
async def on_specialist_button(
    message: Message, state: FSMContext, bot: Bot,
) -> None:
    """Кнопка главного меню «👨‍💼 Связаться со специалистом»."""
    await _handle_specialist_request(message, state, bot)


@router.callback_query(F.data == "specialist_resume")
async def on_specialist_resume(callback: CallbackQuery) -> None:
    """Продолжить заказ с того же места — FSM не сбрасывали, просто прячем
    кнопки из сообщения «передаю специалисту»."""
    await callback.answer("Продолжаем! 👍")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.callback_query(F.data == "specialist_home")
async def on_specialist_home(
    callback: CallbackQuery, state: FSMContext,
) -> None:
    await callback.answer()
    await state.clear()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(
        "Выберите действие:",
        reply_markup=get_start_keyboard(),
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


@router.message(Command("debug_boxes"))
async def cmd_debug_boxes(message: Message, bot: Bot) -> None:
    """Диагностика картинок коробок: берёт первые 3 варианта из папки коробок
    и показывает весь путь загрузки картинок (только для оператора)."""
    if message.from_user.id != settings.OPERATOR_CHAT_ID and message.chat.id != settings.OPERATOR_CHAT_ID:
        return

    import httpx
    from bot.utils.moysklad import FOLDER_BOXES, BASE_URL

    await message.answer("🔍 Диагностика картинок коробок…")

    try:
        items = await moysklad_client.get_products_in_folder(FOLDER_BOXES, expand_images=True)
    except Exception as e:
        await message.answer(f"❌ Ошибка get_products_in_folder: {e}")
        return

    # Берём первые 3 элемента любого типа
    samples = items[:3]
    if not samples:
        await message.answer("❌ Папка коробок пустая")
        return

    headers = {"Authorization": f"Bearer {settings.MOYSKLAD_TOKEN}"}

    for i, it in enumerate(samples, 1):
        lines = [
            f"<b>--- Коробка {i} ---</b>",
            f"type: {it.get('type')}",
            f"name: {it.get('name', '')[:80]}",
            f"id: {it.get('id')}",
            f"images_href: {it.get('images_href')}",
            f"images_rows len: {len(it.get('images_rows') or [])}",
            f"parent_product_href: {it.get('parent_product_href')}",
        ]

        # Пробуем GET images_href
        images_href = it.get("images_href")
        if images_href:
            try:
                async with httpx.AsyncClient(timeout=15, headers=headers) as client:
                    r = await client.get(images_href)
                    resp_data = r.json() if r.status_code == 200 else {"_status": r.status_code, "_body": r.text[:200]}
                rows = resp_data.get("rows") or []
                lines.append(f"GET images_href → status={r.status_code}, rows={len(rows)}")
                if rows:
                    first = rows[0]
                    lines.append(f"  tiny: {(first.get('tiny') or {}).get('href', 'нет')[:80]}")
                    lines.append(f"  miniature: {(first.get('miniature') or {}).get('href', 'нет')[:80]}")
                    lines.append(f"  downloadHref: {(first.get('meta') or {}).get('downloadHref', 'нет')[:80]}")
            except Exception as e:
                lines.append(f"GET images_href → ОШИБКА: {e}")
        else:
            lines.append("images_href: ОТСУТСТВУЕТ")

        # Пробуем parent + /images
        parent_href = it.get("parent_product_href")
        if parent_href:
            parent_images_url = parent_href + "/images"
            try:
                async with httpx.AsyncClient(timeout=15, headers=headers) as client:
                    r = await client.get(parent_images_url)
                    resp_data = r.json() if r.status_code == 200 else {"_status": r.status_code}
                rows = resp_data.get("rows") or []
                lines.append(f"GET parent/images → status={r.status_code}, rows={len(rows)}")
                if rows:
                    first = rows[0]
                    lines.append(f"  tiny: {(first.get('tiny') or {}).get('href', 'нет')[:80]}")
            except Exception as e:
                lines.append(f"GET parent/images → ОШИБКА: {e}")

        # Пробуем скачать байты через fetch_image_bytes
        try:
            img_bytes = await moysklad_client.fetch_image_bytes(it)
            lines.append(f"fetch_image_bytes → {len(img_bytes)} байт" if img_bytes else "fetch_image_bytes → None")
        except Exception as e:
            lines.append(f"fetch_image_bytes → ОШИБКА: {e}")

        await bot.send_message(
            settings.OPERATOR_CHAT_ID,
            "\n".join(lines),
            parse_mode="HTML",
        )

    await message.answer("✅ Диагностика коробок отправлена в чат оператора")
