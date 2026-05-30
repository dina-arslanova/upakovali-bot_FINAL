"""FSM-состояния для сценария оформления заказа."""

from aiogram.fsm.state import State, StatesGroup


class OrderStates(StatesGroup):
    """Состояния машины состояний для сбора заказа."""

    entering_gift_name = State()        # Шаг 1: название подарка
    asking_tech_box = State()           # Шаг 1.5: техника в коробке?
    choosing_packaging_type = State()   # Шаг 2: тип упаковки
    entering_dimensions = State()       # Шаг 3: размеры
    entering_quantity = State()         # Шаг 3: количество
    choosing_box_design = State()       # Шаг 4Б: выбор дизайна коробки
    choosing_warehouse = State()        # Шаг 4Б: выбор склада
    showing_price = State()             # Шаг 5: показ цены
    choosing_recipient = State()        # Шаг 6: получатель
    choosing_occasion = State()         # Шаг 6: повод
    choosing_paper = State()            # Шаг 6.5: выбор бумаги
    choosing_ribbon = State()           # Шаг 6.5: выбор ленты
    confirming_order = State()          # Шаг 7: подтверждение
    awaiting_contact_info = State()     # Шаг 7.5: запрос контакта, если нет @username
    free_chat = State()                 # Фолбэк — свободный диалог с GPT-4o
