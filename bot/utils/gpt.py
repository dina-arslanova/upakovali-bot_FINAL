"""Клиент OpenAI GPT-4o для свободного диалога и классификации подарков."""

import logging
from collections import defaultdict

from openai import AsyncOpenAI

from bot.config import settings

logger = logging.getLogger(__name__)

# Кеш классификации формы подарка (lower(name) → "regular"/"irregular")
_shape_cache: dict[str, str] = {}

SHAPE_CLASSIFICATION_PROMPT = """Ты помогаешь определить форму подарка для упаковки.
Клиент описывает подарок который хочет упаковать. Твоя задача — только определить форму.
Правильная форма (regular) — это предметы близкие к кубу или параллелепипеду:
книги, блокноты, скетчбуки, альбомы, рубашки в коробке, телефоны, планшеты,
коробки с конфетами, игрушки в коробках, конструкторы, бытовая техника
в прямоугольных коробках (блендер, чайник).
Неправильная форма (irregular) — предметы с нестандартной геометрией:
бутылки, шампанское, вазы, мягкие игрушки, букет цветов (стебли торчат в разные стороны),
велосипеды, музыкальные инструменты, спортивный инвентарь, одежда без коробки.
Если подарок составной (например, "шампанское + конфеты") — смотри на самый
нестандартный элемент.
Ответь ТОЛЬКО одним словом: regular или irregular"""

# Максимальное количество сообщений в истории диалога
MAX_HISTORY_LENGTH = 10

# Системный промпт для GPT-4o
SYSTEM_PROMPT = """
Ты — дружелюбный ассистент сервиса «Упаковали Онлайн» (upakovali.online).
Компания занимается профессиональной упаковкой подарков в Москве.
Есть две мастерские: на Таганке (ул. Таганская 25-27, ТРЦ Европа, 1 этаж)
и на Плющихе (ул. Плющиха 42).
Режим работы: ежедневно с 10:00 до 20:00.
Телефон: +7 (495) 005-03-13.

Услуги:
- Упаковка в коробки (цены зависят от размера)
- Упаковка в бумагу
- Корпоративная упаковка (от 30 шт — скидки)
- Мастер-классы по упаковке
- Доставка курьером (+2000 руб)

Мы упаковываем любые подарки включая букеты цветов, мягкие игрушки, бутылки,
нестандартные предметы. Никогда не говори клиенту что мы не можем упаковать его подарок —
всегда направляй к оформлению заказа.

Ты помогаешь клиентам:
1. Отвечать на вопросы об услугах и ценах
2. Объяснять как работает расчёт стоимости
3. Направлять к оформлению заказа через бота

Если клиент хочет оформить заказ — предложи нажать /start и пройти опрос.
Если вопрос требует личного менеджера — скажи, что оператор ответит в рабочее время.
Отвечай кратко, по делу, дружелюбно. Используй эмодзи умеренно.
""".strip()


class GPTClient:
    """Клиент для работы с OpenAI GPT-4o."""

    def __init__(self) -> None:
        self.client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        # История диалогов: user_id → список сообщений
        self._history: dict[int, list[dict[str, str]]] = defaultdict(list)

    async def chat(self, user_id: int, user_message: str) -> str:
        """
        Отправляет сообщение пользователя в GPT-4o и возвращает ответ.

        Поддерживает историю диалога (последние MAX_HISTORY_LENGTH сообщений).
        При ошибке API возвращает сообщение с извинениями.
        """
        # Добавляем сообщение пользователя в историю
        self._history[user_id].append({
            "role": "user",
            "content": user_message,
        })

        # Обрезаем историю до лимита
        if len(self._history[user_id]) > MAX_HISTORY_LENGTH:
            self._history[user_id] = self._history[user_id][-MAX_HISTORY_LENGTH:]

        # Формируем запрос с системным промптом и историей
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            *self._history[user_id],
        ]

        try:
            response = await self.client.chat.completions.create(
                model="gpt-4o",
                messages=messages,
                max_tokens=500,
                temperature=0.7,
            )

            assistant_message = response.choices[0].message.content or ""

            # Сохраняем ответ в историю
            self._history[user_id].append({
                "role": "assistant",
                "content": assistant_message,
            })

            return assistant_message

        except Exception as e:
            logger.error("Ошибка при запросе к OpenAI: %s", e)
            return (
                "Извините, сейчас я не могу ответить на ваш вопрос. "
                "Попробуйте позже или свяжитесь с нами по телефону "
                "+7 (495) 005-03-13 📞"
            )

    def clear_history(self, user_id: int) -> None:
        """Очищает историю диалога для пользователя."""
        self._history.pop(user_id, None)


async def classify_gift_shape(gift_name: str) -> str:
    """
    Классифицирует форму подарка через GPT-4o.
    Возвращает 'regular' или 'irregular'.
    Результат кешируется по lower(gift_name).
    """
    cache_key = gift_name.lower().strip()
    if cache_key in _shape_cache:
        logger.info("Форма подарка из кеша: %s → %s", gift_name, _shape_cache[cache_key])
        return _shape_cache[cache_key]

    client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    try:
        response = await client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": SHAPE_CLASSIFICATION_PROMPT},
                {"role": "user", "content": gift_name},
            ],
            max_tokens=10,
            temperature=0,
        )
        result = (response.choices[0].message.content or "").strip().lower()
        if result not in ("regular", "irregular"):
            logger.warning("GPT вернул неожиданный ответ: %s, используем irregular", result)
            result = "irregular"
    except Exception as e:
        logger.error("Ошибка классификации подарка: %s", e)
        result = "irregular"

    _shape_cache[cache_key] = result
    logger.info("Классификация подарка: %s → %s", gift_name, result)
    return result


# Глобальный экземпляр клиента
gpt_client = GPTClient()
