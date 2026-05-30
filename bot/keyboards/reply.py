"""Клавиатуры для бота (InlineKeyboard и ReplyKeyboard)."""

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)


# Стандартные кнопки навигации, которые добавляются почти ко всем шагам.
NAV_BACK_BUTTON = InlineKeyboardButton(text="↩️ Назад", callback_data="nav_back")
NAV_RESTART_BUTTON = InlineKeyboardButton(text="🔄 Начать заново", callback_data="nav_restart")


def with_nav(kb: InlineKeyboardMarkup, *, allow_back: bool = True) -> InlineKeyboardMarkup:
    """
    Возвращает клавиатуру с добавленным внизу рядом навигации.
    allow_back=False — показывает только «Начать заново» (для первого шага).
    """
    nav_row = [NAV_BACK_BUTTON, NAV_RESTART_BUTTON] if allow_back else [NAV_RESTART_BUTTON]
    return InlineKeyboardMarkup(
        inline_keyboard=[*kb.inline_keyboard, nav_row],
    )


def nav_only_keyboard(*, allow_back: bool = True) -> InlineKeyboardMarkup:
    """Только кнопки навигации — для отдельного сообщения под галереей."""
    return with_nav(InlineKeyboardMarkup(inline_keyboard=[]), allow_back=allow_back)


# --- Главное меню ---

def get_start_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура главного меню после /start."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📦 Рассчитать упаковку")],
            [KeyboardButton(text="❓ Задать вопрос")],
            [KeyboardButton(text="👨‍💼 Связаться со специалистом")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


# --- Шаг 2: Тип упаковки (зависит от формы подарка) ---

def get_packaging_type_keyboard_regular() -> InlineKeyboardMarkup:
    """Клавиатура выбора упаковки для подарка правильной формы."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🎀 Бумага + лента ⭐ (рекомендуем)",
            callback_data="packaging_wrap_only",
        )],
        [InlineKeyboardButton(
            text="📦 Только коробка",
            callback_data="packaging_box_only",
        )],
        [InlineKeyboardButton(
            text="📦🎀 Коробка + бумага + лента",
            callback_data="packaging_box_and_wrap",
        )],
    ])


def get_packaging_type_keyboard_irregular() -> InlineKeyboardMarkup:
    """Клавиатура выбора упаковки для подарка неправильной формы."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📦 Только коробка ⭐ (рекомендуем)",
            callback_data="packaging_box_only",
        )],
        [InlineKeyboardButton(
            text="🎀 Бумага + лента (не рекомендуем)",
            callback_data="packaging_wrap_only",
        )],
        [InlineKeyboardButton(
            text="📦🎀 Коробка + бумага + лента",
            callback_data="packaging_box_and_wrap",
        )],
    ])


# --- Шаг 3: Количество ---

def get_quantity_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура быстрого выбора количества + возврат к вводу размеров."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="1 подарок", callback_data="quantity_1"),
            InlineKeyboardButton(text="✏️ Изменить размеры", callback_data="quantity_edit_dims"),
        ],
    ])


# --- Шаг 4Б: Выбор склада ---

def get_warehouse_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора склада."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📍 Таганка", callback_data="warehouse_taganka")],
        [InlineKeyboardButton(text="📍 Плющиха", callback_data="warehouse_plyushchikha")],
    ])


# --- Шаг 5: После расчёта цены ---

def get_price_result_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура после показа расчёта цены."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Всё подходит, продолжить", callback_data="price_ok")],
        [InlineKeyboardButton(text="🔄 Выбрать другой тип упаковки", callback_data="price_change_type")],
        [InlineKeyboardButton(text="✏️ Изменить размеры", callback_data="price_retry")],
    ])


# --- Шаг 6: Получатель ---

def get_recipient_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора получателя — соответствует boolean-атрибутам МС."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👩 Девушке", callback_data="recipient_female"),
            InlineKeyboardButton(text="👨 Мужчине", callback_data="recipient_male"),
        ],
        [InlineKeyboardButton(text="👶 Ребёнку", callback_data="recipient_child")],
        [InlineKeyboardButton(text="⏭ Пропустить", callback_data="recipient_skip")],
    ])


# --- Шаг 6: Повод ---

def get_occasion_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора повода для подарка."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🎂 День рождения", callback_data="occasion_birthday"),
            InlineKeyboardButton(text="💍 Свадьба", callback_data="occasion_wedding"),
        ],
        [
            InlineKeyboardButton(text="🎄 Новый год", callback_data="occasion_newyear"),
            InlineKeyboardButton(text="🏢 Корпоратив", callback_data="occasion_corporate"),
        ],
        [
            InlineKeyboardButton(text="💝 Валентинов день", callback_data="occasion_valentine"),
            InlineKeyboardButton(text="👶 Рождение ребёнка", callback_data="occasion_baby"),
        ],
        [
            InlineKeyboardButton(text="✍️ Другое", callback_data="occasion_other"),
            InlineKeyboardButton(text="⏭ Пропустить", callback_data="occasion_skip"),
        ],
    ])


# --- Шаг 6.5: Выбор ленты и бумаги ---

def get_design_choice_prompt_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура: выбрать дизайн бумаги/ленты или доверить мастеру."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎀 Выбрать дизайн", callback_data="design_choose")],
        [InlineKeyboardButton(text="✨ Доверяю мастеру", callback_data="design_trust_master")],
    ])


# --- Шаг 7: Подтверждение заказа ---

def get_confirmation_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура подтверждения заказа."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, оформить заказ", callback_data="confirm_yes")],
        [InlineKeyboardButton(text="✏️ Изменить данные", callback_data="confirm_edit")],
        [InlineKeyboardButton(text="🔄 Начать заново", callback_data="confirm_restart")],
    ])


# --- Клавиатура оператора ---

def get_operator_keyboard(
    user_id: int, username: str | None = None
) -> InlineKeyboardMarkup:
    """
    Клавиатура для оператора на сообщении о новом заказе.

    Если у клиента есть @username — добавляем кнопку «Написать клиенту»
    через https://t.me/{username}. Если username нет, кнопку не добавляем,
    иначе Telegram Bot API отклонит всё сообщение целиком из-за невалидной
    кнопки (tg://user?id=X не работает без публичного username клиента).
    """
    rows = [
        [InlineKeyboardButton(text="✅ Взял в работу", callback_data=f"op_take_{user_id}")],
    ]
    if username:
        rows.append([InlineKeyboardButton(
            text="💬 Написать клиенту",
            url=f"https://t.me/{username}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --- Клавиатура в режиме GPT ---

def get_free_chat_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура в режиме свободного диалога с GPT."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Рассчитать упаковку", callback_data="start_order")],
        [InlineKeyboardButton(
            text="👨‍💼 Связаться со специалистом",
            callback_data="escalate_with_question",
        )],
        [InlineKeyboardButton(text="🔄 Главное меню", callback_data="main_menu")],
    ])
