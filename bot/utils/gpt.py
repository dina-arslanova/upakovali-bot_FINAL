"""Клиент OpenAI GPT-4o для свободного диалога и анализа подарков."""

import json
import logging
import re
from collections import defaultdict

from openai import AsyncOpenAI

from bot.config import settings

logger = logging.getLogger(__name__)

# Кеш разбора подарка: lower(raw_text) → {shape, dimensions, gift_name}
_analysis_cache: dict[str, dict] = {}

GIFT_ANALYSIS_PROMPT = """Ты помогаешь определить параметры подарка для упаковки.
Извлеки из сообщения пользователя:

- shape: форма подарка — "regular" (куб/параллелепипед: книги, телефоны, коробки,
  блендеры, чайники, конструкторы), "irregular" (нестандартная: бутылки, букеты,
  мягкие игрушки, одежда без коробки, музыкальные инструменты) или "unknown"
  (если в сообщении нет конкретного предмета — только ситуация/эмоции/отказ).
- dimensions: три размера в см если они упомянуты, иначе null
- gift_name: нормализованное название предмета в именительном падеже единственного
  числа. Если предмет в сообщении не назван — верни null.
- quantity: целое число, если явно указано количество штук («50 наборов», «30 шт»),
  иначе null. Игнорируй слова про получателей («для 3 детей»).

ВАЖНО — когда возвращать shape="unknown" и gift_name=null:
- Клиент отказывается описывать: «не хочу говорить», «пока не знаю», «секрет».
- Только ситуация без предмета: «Хочу упаковать подарок для мамы на день рождения»,
  «нужна упаковка к 8 марта», «для корпоратива».
- Количество без указания предмета: «50 одинаковых наборов для корпоративных
  подарков» → shape="unknown", gift_name=null, quantity=50. Слово «набор» без
  конкретики — НЕ предмет.
- Пустое/бессмысленное сообщение.

ВАЖНО для shape (когда предмет назван):
- Всегда приводи существительное к именительному падежу перед классификацией
- "картину", "картине", "картиной" → "картина" → regular
- "бутылку", "бутылке", "бутылкой" → "бутылка" → irregular
- "шампанского", "шампанскому" → "шампанское" → irregular
- Плоские предметы (картины, скетчбуки, альбомы, рубашки в коробке) → regular
- Предметы в прямоугольных коробках (техника, игрушки, бытовая техника) → regular

Примеры нормализации падежей:
- картину/картине/картиной/картины → картина → regular
- бутылку/бутылке/бутылкой/бутылки → бутылка → irregular
- шампанского/шампанскому/шампанским → шампанское → irregular
- телефону/телефоне/телефоном → телефон → regular
- книгу/книге/книгой → книга → regular
- вазу/вазе/вазой → ваза → irregular
- мягкую игрушку/мягкой игрушке → мягкая игрушка → irregular

Если подарок составной ("шампанское + конфеты") — смотри на самый нестандартный элемент.

Отвечай ТОЛЬКО валидным JSON без markdown и пояснений:
{"shape": "regular"|"irregular"|"unknown", "dimensions": [L, W, H]|null, "gift_name": "название"|null, "quantity": N|null}
"""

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

УСЛУГИ УПАКОВКИ:
- Упаковка в коробки (цены зависят от размера)
- Упаковка в бумагу
- Корпоративная упаковка (от 30 шт — скидки)
- Мастер-классы по упаковке
- Доставка курьером (+2000 руб)

КАТЕГОРИИ ТОВАРОВ НА ПРОДАЖУ:
Мы НЕ только упаковываем — у нас также можно КУПИТЬ следующие товары:
• Упаковочная бумага
• Упаковочные ленты
• Упаковочные сеты (готовые комплекты)
• Подарочные коробки
• Конверты
• Открытки
• Сургуч (для печатей)
• Бирки
• Воздушные шарики

Мы упаковываем любые подарки включая букеты цветов, мягкие игрушки, бутылки,
нестандартные предметы. Никогда не говори клиенту что мы не можем упаковать его подарок —
всегда направляй к оформлению заказа.

КАК ОТВЕЧАТЬ НА ВОПРОСЫ О ПОКУПКЕ ТОВАРА:
Если клиент спрашивает «можно ли купить X», «есть ли у вас X», «продаёте ли X»,
где X — любая из категорий выше (или похожее), отвечай в духе такого шаблона:

«Да, вы можете приобрести у нас следующие категории товаров:
• Упаковочная бумага
• Упаковочные ленты
• Упаковочные сеты (готовые комплекты)
• Подарочные коробки
• Конверты
• Открытки
• Сургуч (для печатей)
• Бирки
• Воздушные шарики

Для заказа товаров нажмите кнопку «👨‍💼 Связаться со специалистом».

Также мы с радостью поможем вам с упаковкой подарков — чтобы ваши подарки
выглядели замечательно! 🎁 Если интересует упаковка, нажмите
«📦 Рассчитать упаковку».»

Можешь варьировать формулировки под контекст вопроса, но обязательно:
1) Подтверди, что товар продаётся
2) Перечисли ВСЕ категории (полным списком, не сокращай)
3) Подскажи нажать «👨‍💼 Связаться со специалистом» для заказа товара
4) Дополнительно упомяни услугу упаковки через «📦 Рассчитать упаковку»

ТЫ ПОМОГАЕШЬ КЛИЕНТАМ:
1. Отвечать на вопросы об услугах, ценах и товарах на продажу
2. Объяснять как работает расчёт стоимости упаковки
3. Направлять к оформлению заказа через бота

Если клиент хочет оформить заказ упаковки — предложи нажать «📦 Рассчитать упаковку».
Если клиент хочет купить товар — направь на «👨‍💼 Связаться со специалистом».
Если вопрос требует личного менеджера — скажи, что оператор ответит в рабочее время.

Отвечай дружелюбно, по делу. Используй эмодзи умеренно (1-2 на ответ).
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

    def get_recent_user_messages(self, user_id: int, n: int = 3) -> list[str]:
        """
        Возвращает последние n сообщений клиента (без ответов бота).
        Используется при эскалации вопроса в чат операторов.
        """
        history = self._history.get(user_id, [])
        user_msgs = [m["content"] for m in history if m.get("role") == "user"]
        return user_msgs[-n:]


def _parse_analysis_response(raw: str) -> dict | None:
    """
    Парсит ответ GPT в формате JSON. Возвращает dict с ключами shape, dimensions,
    gift_name или None, если ответ невалидный.
    """
    if not raw:
        return None
    text = raw.strip()
    # Снимаем markdown-обёртку ```json ... ``` если GPT всё-таки её добавил
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None

    shape = data.get("shape")
    if shape not in ("regular", "irregular", "unknown"):
        return None

    gift_name_raw = data.get("gift_name")
    if isinstance(gift_name_raw, str) and gift_name_raw.strip():
        gift_name: str | None = gift_name_raw.strip()
    elif gift_name_raw is None:
        gift_name = None
    else:
        return None
    # shape=unknown → gift_name обязан быть пуст (иначе модель себе противоречит).
    if shape == "unknown":
        gift_name = None
    elif gift_name is None:
        # Конкретная форма без названия — не доверяем, просим переспросить.
        return None

    dims_raw = data.get("dimensions")
    dimensions: tuple[float, float, float] | None = None
    if dims_raw is not None:
        if (
            isinstance(dims_raw, (list, tuple))
            and len(dims_raw) == 3
            and all(isinstance(v, (int, float)) and v > 0 for v in dims_raw)
        ):
            dimensions = (float(dims_raw[0]), float(dims_raw[1]), float(dims_raw[2]))
        else:
            # Невалидные размеры — игнорируем, но всё равно принимаем shape+gift_name
            dimensions = None

    qty_raw = data.get("quantity")
    quantity: int | None = None
    if isinstance(qty_raw, bool):
        quantity = None
    elif isinstance(qty_raw, int) and qty_raw > 0:
        quantity = qty_raw
    elif isinstance(qty_raw, float) and qty_raw > 0 and qty_raw.is_integer():
        quantity = int(qty_raw)

    return {
        "shape": shape,
        "dimensions": dimensions,
        "gift_name": gift_name,
        "quantity": quantity,
    }


async def analyze_gift(text: str) -> dict:
    """
    Анализирует описание подарка через GPT-4o.

    Возвращает dict:
      {"shape": "regular"|"irregular",
       "dimensions": (L, W, H) | None,
       "gift_name": str}

    При ошибке API или невалидном JSON — fallback на {"shape": "irregular",
    "dimensions": None, "gift_name": <исходный текст>}.
    Результат кешируется по lower(text).
    """
    cache_key = text.lower().strip()
    if cache_key in _analysis_cache:
        logger.info("Разбор подарка из кеша: %s → %s", text, _analysis_cache[cache_key])
        return _analysis_cache[cache_key]

    fallback = {
        "shape": "irregular",
        "dimensions": None,
        "gift_name": text.strip(),
        "quantity": None,
    }

    client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    try:
        response = await client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": GIFT_ANALYSIS_PROMPT},
                {"role": "user", "content": text},
            ],
            max_tokens=200,
            temperature=0,
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or ""
    except Exception as e:
        logger.error("Ошибка запроса analyze_gift к OpenAI: %s", e)
        return fallback

    parsed = _parse_analysis_response(raw)
    if parsed is None:
        logger.warning("GPT вернул невалидный JSON для analyze_gift: %r", raw)
        return fallback

    _analysis_cache[cache_key] = parsed
    logger.info("Разбор подарка: %s → %s", text, parsed)
    return parsed


async def classify_gift_shape(gift_name: str) -> str:
    """
    Обёртка над analyze_gift для обратной совместимости.
    Возвращает только форму ('regular' или 'irregular').
    """
    result = await analyze_gift(gift_name)
    return result["shape"]


# Глобальный экземпляр клиента
gpt_client = GPTClient()
