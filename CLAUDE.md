# CLAUDE.md — Контекст проекта upakovali_bot

## О проекте
Telegram-бот для «Упаковали Онлайн» (upakovali.online) — сервис упаковки подарков в Москве.
Дипломный проект (ВКР). Автоматизирует сбор заказов на упаковку подарков.
Две мастерские: Таганка (ул. Таганская 25-27, ТРЦ Европа) и Плющиха (ул. Плющиха 42).
Режим работы: ежедневно 10:00–20:00. Телефон: +7 (495) 005-03-13.

## Стек технологий

Из `requirements.txt`:
- Python 3.11+
- `aiogram>=3.19.0` — async Telegram Bot API фреймворк
- `sqlalchemy[asyncio]>=2.0.36` + `asyncpg>=0.30.0` — async ORM + драйвер PostgreSQL
- `alembic>=1.14.1` — миграции БД
- `pydantic-settings>=2.7.1` + `python-dotenv>=1.0.1` — конфигурация из .env
- `openai>=1.59.9` — GPT-4o
- `httpx>=0.28.1` — HTTP-клиент для API Мой склад
- `pytest>=8.3.4` + `pytest-asyncio>=0.25.2` — тесты

Запуск: `python main.py`

## Структура проекта

```
main.py                          — точка входа, сборка Bot+Dispatcher, polling
bot/
  config.py                      — pydantic-settings (читает .env)
  constants.py                   — MAX_ORDER_QUANTITY = 10_000
  handlers/
    start.py                     — /start, /help, /order, /cancel, /status, /specialist,
                                    /refresh_catalog, /debug_stock, /test_notify, /chatid
    order_flow.py                — FSM-сценарий заказа (весь бизнес-флоу)
    fallback.py                  — перехват вне-FSM сообщений → GPT-4o (free_chat)
  keyboards/
    reply.py                     — все InlineKeyboard и ReplyKeyboard
  middlewares/
    db.py                        — DatabaseMiddleware (передаёт AsyncSession в хендлеры)
  states/
    order.py                     — OrderStates (StatesGroup)
  utils/
    moysklad.py                  — MoyskladClient: API МС, нормализация, кеш
    pricing.py                   — чистые алгоритмы: тип упаковки, фитмент, скидки, парсинг
    gallery.py                   — show_products_gallery: медиагруппа + инлайн-кнопки
    gpt.py                       — GPTClient (чат), analyze_gift (классификация)
    formatting.py                — clean_product_name: убирает мусорные префиксы/суффиксы
db/
  models.py                      — Order, MessageLog, OrderStatus, PackagingType, MessageRole
  session.py                     — create_async_engine, async_sessionmaker
scripts/
  explore_moysklad*.py           — диагностика API МС
data/debug/                      — дампы ответов API МС
```

## FSM состояния (полный список)

```python
class OrderStates(StatesGroup):
    entering_gift_name      # Шаг 1: клиент описывает подарок текстом
    asking_tech_box         # Шаг 1.5: "техника в коробке?" (условный)
    choosing_packaging_type # Шаг 2: wrap_only / box_only / box_and_wrap
    entering_dimensions     # Шаг 3а: ввод размеров подарка (если нет из GPT)
    entering_quantity       # Шаг 3б: количество подарков
    choosing_box_design     # Шаг 4: галерея коробок, клиент выбирает дизайн
    choosing_warehouse      # Шаг 4.5: Таганка / Плющиха (если коробка есть на обоих)
    showing_price           # Шаг 5: показ рассчитанной цены + кнопки
    choosing_recipient      # Шаг 6а: для кого (Мужчине/Девушке/Ребёнку/пропуск)
    choosing_occasion       # Шаг 6б: повод (ДР/Свадьба/НГ/…/другое/пропуск)
    choosing_paper          # Шаг 6в: галерея бумаги или «доверяю мастеру»
    choosing_ribbon         # Шаг 6г: галерея лент или «доверяю мастеру»
    confirming_order        # Шаг 7: саммари заказа + подтверждение
    free_chat               # Фолбэк: свободный диалог с GPT-4o
```

## Полный флоу заказа

### Шаг 1: entering_gift_name
1. Клиент вводит текст ("айфон", "бутылка шампанского", "50 наборов для корпоратива")
2. `analyze_gift()` → GPT-4o → JSON `{shape, dimensions, gift_name, quantity}`
3. Если `shape=unknown` или нет `gift_name` → переспрашиваем (остаёмся в том же состоянии)
4. Если техника И нет размеров → `asking_tech_box` (в коробке / без коробки)
5. Если есть размеры из GPT → пропускаем `entering_dimensions`
6. Если есть quantity из GPT → сохраняем, позже пропускаем `entering_quantity`
7. Переходим → `choosing_packaging_type`

### Шаг 2: choosing_packaging_type
- Кнопки зависят от `gift_shape`:
  - `regular` → рекомендуем «бумага + лента»
  - `irregular` → рекомендуем «только коробка»
- Если уже есть размеры И количество → сразу в `_process_after_quantity`
- Если только размеры → сразу в `entering_quantity`
- Иначе → `entering_dimensions`

### Шаг 3: entering_dimensions + entering_quantity
- Размеры: парсинг через `parse_dimensions()` (поддерживает пробел, ×, x, запятая)
- Максимальный размер: 200 см → уведомление оператора, state.clear()
- Количество: текст или кнопка «1 подарок», max = 10 000
- Превышение max → «крупный заказ», уведомление оператора, state.clear()

### ВЕТКА А — Бумага + лента (wrap_only)

`_handle_wrap_only` → `determine_wrap_type(l, w, h)` → `find_wrap_service(type, size)` → цена → `showing_price`

После `price_ok` → `choosing_recipient` → `choosing_occasion` → `choosing_paper` → `choosing_ribbon` → `confirming_order`

### ВЕТКА Б — Только коробка (box_only)

`_handle_box_selection` → `find_suitable_boxes()` → остатки → минимальный размер → галерея → `choosing_box_design`

После выбора коробки → `choosing_warehouse` (если есть на обоих складах) → цена → `showing_price`

После `price_ok` → **пропускаем** получателя/повод/бумагу/ленту → сразу `_show_summary` → `confirming_order`

### ВЕТКА В — Коробка + бумага + лента (box_and_wrap)

Как Б до `showing_price`. После `price_ok` → полный флоу получателя/повода/бумаги/ленты → `confirming_order`.

Особенность: в `_show_box_price` бумажная упаковка считается по габаритам **коробки** (`determine_wrap_type(box.length, box.width, box.height)`), а не подарка.

### Шаг 5: showing_price — кнопки
- «✅ Всё подходит» → следующий шаг по ветке
- «🔄 Выбрать другой тип упаковки» → `choosing_packaging_type`
- «✏️ Изменить размеры» → `entering_dimensions`

### Шаг 6: choosing_paper — фильтрация
Каскад: `(пол AND повод)` → только пол → все бумаги.
Универсальная бумага (без атрибутов пола/повода) подходит всем.
Кнопка «🔄 Показать все варианты» → `show_all=True`, без фильтра.

### Шаг 7: confirming_order
- «✅ Да, оформить» → запись в Order (PostgreSQL) + уведомление оператора
- «✏️ Изменить данные» → `entering_dimensions`
- «🔄 Начать заново» → `entering_gift_name`

## Интеграция с Мой склад

```
BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
API_TIMEOUT = 20 сек
MAX_CONCURRENT_REQUESTS = 3 (Semaphore для API запросов)
Semaphore(5) для параллельной загрузки картинок
```

### Правильный endpoint для товаров
```
GET /entity/assortment?filter=productFolder=<full-href>&limit=100&offset=N
```
**НЕ** `/entity/product` — на нём `productFolder` возвращает 412.
**НЕ** кодировать query string — МС возвращает 412 на `%3D` в filter.
URL строим вручную в `_http_get`.

### ID папок (актуальные значения из `bot/utils/moysklad.py`)
```python
FOLDER_BOXES        = "7b74128b-e95b-11ec-0a80-0e3100324a6e"  # Подарочные коробки
FOLDER_PAPER_U      = "b2af4aa2-b482-11ed-0a80-0db30037a561"  # Бумага U (24 товара)
FOLDER_RIBBONS_SALE = "fe34441d-4c33-11f0-0a80-0259000c9bfb"  # Ленты на продажу
FOLDER_WRAP_DIZ     = "c6bec9f1-7ff3-11ed-0a80-02790001baea"  # Диз Упаковка (услуги)
```
Папка «Упаковка» `c5a34281-7ff3-11ed-0a80-02790001ba47` — **не используется** (другие цены).
Ленты тянем через `get_products_in_folder_tree` (корень + подпапки Атлас/Репс).

### Картинки
Стратегия в `fetch_image_bytes`:
1. `GET images_href` → `rows[0].meta.downloadHref` → GET с Bearer + `follow_redirects=True` → полноразмерный JPG/PNG
2. Fallback: `miniature.href` с Bearer
3. Fallback: `tiny.href` (публичный, ~2 КБ)
4. Для variant без картинки: берём у `parent_product` (`/entity/product/{parent_id}/images`)

Кеш байт картинок: `dict[product_id → (bytes|None, timestamp)]`, TTL 5 мин.
Telegram не умеет сам скачать URL МС (нестандартный порт) → отправляем как `BufferedInputFile`.

### Цены
- `salePrices[i].value / 100` (хранятся в копейках)
- «Цена продажи» — priceType externalCode = `"cbcf493b-55bc-11d9-848a-00112f43529a"`
- Скидки: `≥100 шт → −20%`, `≥30 шт → −10%` (функция `calculate_price` в `pricing.py`)

### Остатки
```
GET /report/stock/bystore?filter=productFolder=<href>
```
Возвращает `rows[].stockByStore[]` с полями `{name, stock}`.
Маппинг складов: `"UPAKOVALI - Taganka"` → «Таганка», `"UPAKOVALI.ONLINE"` → «Плющиха».
Остатки **не кешируются** — всегда свежие.

### Кеш
| Данные | TTL |
|---|---|
| Список товаров по папке | 5 мин (`CACHE_TTL = 300`) |
| Услуги упаковки (Диз Упаковка) | 1 мин (`SERVICES_CACHE_TTL = 60`) |
| URL картинок | 5 мин |
| Байты картинок | 5 мин |
| Остатки | без кеша |

Сброс вручную: `/refresh_catalog` → `moysklad_client.clear_cache()`

### Уникальный ключ товара
`uid = code + "|" + article` (либо только `code`, если article == null).
`id` (UUID) используется только для внутренних API-запросов.
Дедупликация по code/article не делается — одинаковые коды у разных товаров норма.

### Атрибуты (boolean) — для фильтрации бумаги
- Пол: `"Мужчине"`, `"Девушке"`, `"Ребенку"` (именно так в МС, без мягкого знака у Ребенку)
- Повод: `"День рождения"`, `"Новый год"`, `"Свадьба"`, `"Корпоратив"`, `"Рождение ребёнка"`, `"Валентинов день"`, `"Выпускной"`, `"Другое"`

## Алгоритм подбора упаковки бумагой

1. `determine_wrap_type(l, w, h)` → `("flat"|"cube", size_int)`
   - `size = max(l,w,h)`, округлить до кратного 10 (минимум 10)
   - `flat` если `min_side < size / 2`, иначе `cube`
2. `find_wrap_service(wrap_type, required_size)` → первый сервис из «Диз Упаковка» с `type=wrap_type` и `size ≥ required_size`
3. Для `box_and_wrap`: размеры берём у коробки, **не у подарка**

Округление (не стандартный banker's round):
```python
int(math.floor(value / 10 + 0.5) * 10)
# 45 → 50, 44 → 40, 25 → 30, 55 → 60
```

## Алгоритм подбора коробок

1. `find_suitable_boxes(gift_l, gift_w, gift_h, quantity)` → все коробки из FOLDER_BOXES с парсинг-размерами, куда подарок входит
2. `box_fits(gift, box)`: сортировать обе тройки по убыванию, сравнить попарно (gift ≤ box)
3. Коробки без размеров (~30%) скипаются при автоподборе; появляются в «Показать все» с пометкой «нестандартные»
4. `attach_stocks(candidates, folder_id=FOLDER_BOXES)` → одним batch-запросом `/report/stock/bystore`
5. `_narrow_to_min_available_size(boxes, quantity, min_variants=3)`:
   - Группировка по ключу `(max, mid, min)` сторон (reverse sort) — `_box_size_key`
   - Лексикографический порядок: `(40,30,5)` < `(40,30,10)` < `(40,40,40)` — плоские раньше кубов
   - Начинаем с минимальной группы с остатком `≥ quantity`
   - Если вариантов < 3 — добираем из следующих групп по возрастанию размера
6. Загрузка картинок пула `[: GALLERY_MAX_SHOWN * 2]` через `_load_images_partial` (таймаут 20 сек)
7. Сэмпл из успешно загруженных: до `GALLERY_MAX_SHOWN = 10`
8. Кнопка «🔄 Показать все» → вся группа минимального размера (не переключается на следующий)

## GPT-4o

### analyze_gift (классификация подарка)
Model: `gpt-4o`, `temperature=0`, `response_format={"type": "json_object"}`

Возвращает JSON:
```json
{"shape": "regular"|"irregular"|"unknown", "dimensions": [L,W,H]|null, "gift_name": "имя"|null, "quantity": N|null}
```

- `regular`: книги, телефоны, коробки, бытовая техника, плоские предметы в коробке
- `irregular`: бутылки, букеты, мягкие игрушки, одежда без коробки
- `unknown`: нет конкретного предмета → переспрашиваем (gift_name возвращается null)
- Нормализация падежей: «картину» → «картина»; «шампанского» → «шампанское»
- Кеш: `dict[lower(text) → result]` в памяти процесса

Fallback при ошибке API или невалидном JSON:
`{"shape": "irregular", "dimensions": None, "gift_name": raw_text, "quantity": None}`

### GPTClient (свободный диалог)
Model: `gpt-4o`, `temperature=0.7`, `max_tokens=500`
История диалога: последние 10 сообщений на пользователя (in-memory defaultdict).
Системный промпт: роль ассистента «Упаковали Онлайн», адреса, часы работы, телефон, список услуг.
При ошибке: возвращает текст с телефоном поддержки.

## Галерея товаров (show_products_gallery)

Функция в `bot/utils/gallery.py`. Используется для коробок, бумаги, лент.

Порядок отправки в чат:
1. `send_media_group` — до 10 фото. Caption только у первого (ограничение Telegram).
2. Fallback при ошибке медиагруппы: текст + фото по одному.
3. Если нет картинок вообще — только текстовое сообщение.
4. Разделитель «Нестандартные варианты» (если есть `is_nonstandard`).
5. Отдельное сообщение с InlineKeyboard (кнопки по 2 в ряд).
6. Кнопка «🔄 Показать все варианты» → callback `{prefix}__all__` (если `show_all_button=True`).
7. Кнопка «⏭ Доверяю мастеру» → callback `{prefix}__trust__` (если `show_trust_master=True`).

`image_bytes` сохраняются в FSM state → переиспользуются в саммари без повторного запроса к МС.
Стандарт callback_data: `{prefix}{UUID}` = 4+36 = 40 байт (лимит 64 байта).

Константы в `order_flow.py`:
```python
GALLERY_MAX_SHOWN    = 10
MIN_BOX_VARIANTS     = 3
IMAGE_LOAD_TIMEOUT   = 20   # сек
CATALOG_FETCH_TIMEOUT = 15  # сек
```

## Уведомление оператора

Отправляется в `OPERATOR_CHAT_ID` при:
- `confirm_yes` — новый заказ (полное саммари)
- Нестандартный габарит > 200 см
- Крупный заказ > 10 000 шт
- Нет подходящих коробок / упаковки
- Запрос специалиста (`/specialist` или кнопка главного меню)

Формат уведомления о заказе:
```
🔔 НОВЫЙ ЗАКАЗ #<первые 8 символов UUID>
👤 Клиент: @username (ID: 123456)
💬 Запрос клиента: <raw_input — оригинальный текст, введённый клиентом>
🎁 Подарок: <gift_name>
📏 Размеры подарка: L×W×H см
📦 Упаковка: <тип>
  📦 Коробка <дизайн> L×W×H: <цена> ₽/шт [код: XX | арт: YY]
  🎀 Упаковка Плоская/Кубовая N: <цена> ₽/шт
📍 Пункт выдачи: Таганка/Плющиха
🔢 Количество: N шт
💰 Сумма: NNNN ₽
👤 Получатель: Девушке/Мужчине/Ребёнку
🎉 Повод: День рождения/…
📄 Бумага: <название> [код: XX]
🎀 Лента: <название> [код: XX]
🕐 YYYY-MM-DD HH:MM МСК
```

Кнопки оператора: «✅ Взял в работу» (`op_take_{user_id}`), «💬 Написать клиенту» (`tg://user?id={user_id}`).

## БД (db/models.py)

**Order** (`orders`):
- `id` UUID PK, auto-generated
- `telegram_user_id` BigInt, `telegram_username` String(255)
- `status` Enum: `collecting / calculated / confirmed / handed_to_operator`
- `packaging_type` Enum: `box / paper`
- `gift_name`, `gift_shape` (regular/irregular)
- `gift_length_cm`, `gift_width_cm`, `gift_height_cm` Float
- `quantity` Int
- `packaging_option` String: `wrap_only / box_only / box_and_wrap`
- `selected_box_code`, `selected_box_name`, `box_design`
- `warehouse` String: `taganka / plyushchikha / any`
- `price_retail`, `price_from_30`, `price_from_100` Float
- `recipient_gender`, `occasion`, `extra_notes`
- `selected_ribbon`, `selected_paper` (uid товаров)
- `created_at`, `updated_at` DateTime(timezone=True)

**MessageLog** (`messages_log`):
- `id` UUID PK
- `order_id` UUID FK → orders (nullable)
- `telegram_user_id` BigInt
- `role` Enum: `user / assistant`
- `content` Text
- `created_at`

БД: async (asyncpg), `pool_size=5, max_overflow=10`.
FSM storage: `MemoryStorage` — данные в памяти, теряются при рестарте бота.

## Переменные окружения (.env)

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token          # токен от @BotFather
OPENAI_API_KEY=your_openai_api_key                  # ключ OpenAI
MOYSKLAD_TOKEN=your_moysklad_api_token               # Bearer-токен API МС
DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/upakovali_bot
OPERATOR_CHAT_ID=telegram_chat_id                   # ID группы/чата операторов
```

`OPERATOR_CHAT_ID` — получить через `/chatid` в нужном чате.

## Команды бота

| Команда | Что делает |
|---|---|
| `/start` | Приветствие + главное меню (ReplyKeyboard) |
| `/order` | Начать новый заказ → `entering_gift_name` |
| `/cancel` | Отменить текущий заказ, очистить FSM state |
| `/help` | Справка: адреса, часы, телефон, список услуг |
| `/status` | Текущий шаг FSM + накопленные данные (подарок, тип, размеры, кол-во) |
| `/specialist` | Уведомить оператора, приостановить заказ. Работает из любого FSM-состояния |
| `/refresh_catalog` | Сбросить все кеши МС + показать текущий прайс услуг «Диз Упаковка» |
| `/debug_stock` | Дамп сырого JSON МС в чат оператора. Только из OPERATOR_CHAT_ID |
| `/test_notify` | Тестовая отправка уведомления в OPERATOR_CHAT_ID |
| `/chatid` | Показать ID текущего чата (для настройки OPERATOR_CHAT_ID) |

Кнопки главного меню (ReplyKeyboard):
- «📦 Рассчитать упаковку» → `entering_gift_name`
- «❓ Задать вопрос» → `free_chat` (GPT-4o диалог)
- «👨‍💼 Связаться со специалистом» → уведомление оператора

## Ключевые константы

```python
# bot/constants.py
MAX_ORDER_QUANTITY = 10_000  # превышение → крупный заказ, ручной расчёт

# bot/utils/pricing.py
MAX_PACK_SIZE = 200           # max габарит подарка в см

# bot/handlers/order_flow.py
GALLERY_MAX_SHOWN    = 10     # макс. фото в галерее
MIN_BOX_VARIANTS     = 3      # мин. вариантов коробок перед добором
IMAGE_LOAD_TIMEOUT   = 20     # сек: таймаут загрузки картинок
CATALOG_FETCH_TIMEOUT = 15    # сек: таймаут списка товаров из МС

# bot/utils/moysklad.py
CACHE_TTL          = 300      # 5 мин: товары, картинки
SERVICES_CACHE_TTL = 60       # 1 мин: услуги упаковки
MAX_CONCURRENT_REQUESTS = 3   # Semaphore для API
# image semaphore = 5 (баланс: 10 → 429 от МС, 3 → медленно)
```

## Форматирование названий (bot/utils/formatting.py)

`clean_product_name(name, product_type)` — убирает технический мусор из названий МС:
- `"paper"` → срезает «Упаковочная бумага –», суффиксы «, 1 лист (0,7*1 м)», «70×100 см» и т.д.
- `"ribbon"` → срезает «Лента репс. 25мм, » / «Лента атлас. 25мм, » / «Лента метр»
- `"box"` → срезает «Коробка подарочная», скобки с размерами, «Куб 20» внутри имени
- Иначе → без изменений

Результат: вместо «Лента репс. 25мм, синий» → «Синий»; вместо «Коробка подарочная FOREST GREEN (60×45×15)» → «FOREST GREEN».

## Запуск проекта

```bash
pip install -r requirements.txt
cp .env.example .env          # заполнить все 5 переменных
alembic upgrade head          # применить миграции PostgreSQL
python main.py                # запустить бота
```

Логи: консоль + `bot.log` (UTF-8).

## Известные особенности и ограничения

- **Telegram медиагруппа**: максимум 10 фото, caption только у первого.
- **Callback data**: лимит 64 байта. Используем `{prefix}{UUID}` = 4+36 = 40 байт — запас есть.
- **Мой склад has_image**: поле из assortment ненадёжно (у variant часто 0 при реальных картинках). Всегда запрашиваем `/images` напрямую.
- **Коробки без размеров**: ~30% коробок — нет парсинг-размеров → скипаются при автоподборе, доступны через «Показать все» с пометкой «нестандартные».
- **URL кодирование МС**: НЕЛЬЗЯ URL-кодировать filter-параметры → 412.
- **FSM Storage**: MemoryStorage → данные теряются при рестарте бота. Заказы в БД сохраняются только после `confirm_yes`.
- **GPT кеш**: in-memory dict, теряется при рестарте.
- **Ленты без картинок**: если `/images` пустой у variant и parent → показывается текстом без фото.
- **Скидки**: в БД записываем только `price_retail`. `price_from_30`/`price_from_100` всегда None.
- **Роутеры**: порядок регистрации критичен: `start.router → order_flow.router → fallback.router`. `/specialist` в start.router перекрывает state-specific хендлеры order_flow.
- **Уведомления**: `telegram_user_id`/`username` берём из FSM state (сохраняются в `on_gift_name`), не из callback.from_user — callback могут приходить от оператора или самого бота.
- **extra_notes**: поле в БД есть, шаг сбора пожеланий в FSM **не реализован**.

## TODO / известные задачи

- Проверить флоу коробок с вариантами: что родители с `variantsCount > 0` корректно заменяются на варианты.
- Краткосрочный кеш остатков (10–30 сек) если параллельные `/bystore` начнут бить rate limit МС.
- Реализовать шаг `extra_notes` (сбор пожеланий от клиента).
- Заполнять `price_from_30`/`price_from_100` при сохранении заказа.
