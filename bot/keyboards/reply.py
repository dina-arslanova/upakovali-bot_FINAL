"""Клавиатуры для бота (InlineKeyboard и ReplyKeyboard)."""

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)


# --- Главное меню ---

def get_start_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура главного меню после /start."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📦 Рассчитать упаковку")],
            [KeyboardButton(text="❓ Задать вопрос")],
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
    """Клавиатура быстрого выбора количества."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="1 подарок", callback_data="quantity_1")],
    ])


# --- Шаг 4Б: Выбор дизайна коробки ---

def get_box_design_button(design_id: str) -> InlineKeyboardMarkup:
    """Кнопка выбора конкретного дизайна коробки."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✅ Выбрать этот дизайн",
            callback_data=f"design_{design_id}",
        )],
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


# --- Шаг 6: Пожелания (спросить хочет ли добавить) ---

def get_wishes_prompt_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура: добавить пожелания или пропустить."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Добавить пожелания", callback_data="wishes_add")],
        [InlineKeyboardButton(text="⏭ Пропустить", callback_data="wishes_skip")],
    ])


# --- Шаг 6: Получатель ---

def get_recipient_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора получателя подарка."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👩 Девушка/Женщина", callback_data="recipient_female"),
            InlineKeyboardButton(text="👨 Мужчина", callback_data="recipient_male"),
        ],
        [
            InlineKeyboardButton(text="👧 Девочка", callback_data="recipient_girl"),
            InlineKeyboardButton(text="👦 Мальчик", callback_data="recipient_boy"),
        ],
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


# --- Шаг 6: Дополнительные пожелания ---

def get_extra_notes_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура для шага дополнительных пожеланий."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ Нет пожеланий", callback_data="notes_skip")],
    ])


# --- Шаг 6.5: Выбор ленты и бумаги ---

def get_design_choice_prompt_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура: выбрать дизайн бумаги/ленты или доверить мастеру."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎀 Выбрать дизайн", callback_data="design_choose")],
        [InlineKeyboardButton(text="✨ Доверяю мастеру", callback_data="design_trust_master")],
    ])


def get_ribbon_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора ленты."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🍫 Шоколадная", callback_data="ribbon_shokoladnii"),
            InlineKeyboardButton(text="⬜ Белая", callback_data="ribbon_belii"),
        ],
        [
            InlineKeyboardButton(text="⬛ Чёрная", callback_data="ribbon_chernii"),
            InlineKeyboardButton(text="🔴 Красная", callback_data="ribbon_krasnii"),
        ],
    ])


def get_paper_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора бумаги."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Gentle Blue", callback_data="paper_gentle_blue_ribbons"),
            InlineKeyboardButton(text="Confetti", callback_data="paper_confetti"),
            InlineKeyboardButton(text="Pinki Stars", callback_data="paper_pinki_stars"),
        ],
        [
            InlineKeyboardButton(text="Glamping", callback_data="paper_glamping"),
            InlineKeyboardButton(text="Blossom Blue", callback_data="paper_blossom_blue"),
            InlineKeyboardButton(text="Outdoor Soul", callback_data="paper_outdoor_soul_escape"),
        ],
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

def get_operator_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Клавиатура для оператора на сообщении о новом заказе."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Взял в работу", callback_data=f"op_take_{user_id}")],
        [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
    ])


# --- Клавиатура в режиме GPT ---

def get_free_chat_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура в режиме свободного диалога с GPT."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Рассчитать упаковку", callback_data="start_order")],
        [InlineKeyboardButton(text="🔄 Главное меню", callback_data="main_menu")],
    ])
