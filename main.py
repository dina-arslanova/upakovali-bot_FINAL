"""Точка входа: инициализация и запуск Telegram-бота «Упаковали Онлайн»."""

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.config import settings
from bot.handlers import fallback, order_flow, start
from bot.middlewares.db import DatabaseMiddleware

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)


async def main() -> None:
    """Запуск бота."""
    logger.info("Запуск бота «Упаковали Онлайн»...")

    # Дамп кнопок главного меню — быстрый способ убедиться, что работающий
    # процесс действительно содержит свежий билд. Если клиент сообщает
    # «не вижу кнопку», первый вопрос — совпадает ли этот список с тем,
    # что ожидалось.
    from bot.keyboards.reply import get_start_keyboard
    _start_kb = get_start_keyboard()
    logger.info(
        "[keyboard] startup main menu → %s",
        [b.text for row in _start_kb.keyboard for b in row],
    )

    # Инициализация бота
    bot = Bot(
        token=settings.TELEGRAM_BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    # Инициализация диспетчера с хранилищем FSM в памяти
    dp = Dispatcher(storage=MemoryStorage())

    # Подключаем middleware для БД
    dp.message.middleware(DatabaseMiddleware())
    dp.callback_query.middleware(DatabaseMiddleware())

    # Middleware трекинга активности — обновляет last_activity_at
    # у активного черновика на каждом сообщении/клике клиента.
    from bot.middlewares.activity import ActivityTrackingMiddleware
    dp.message.middleware(ActivityTrackingMiddleware())
    dp.callback_query.middleware(ActivityTrackingMiddleware())

    # Регистрируем роутеры (порядок важен: start → order_flow → fallback)
    dp.include_router(start.router)
    dp.include_router(order_flow.router)
    dp.include_router(fallback.router)

    # Удаляем вебхук (на случай если был установлен) и запускаем polling
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Бот запущен и готов к работе!")

    # Прогрев кеша в фоне — чтобы первый пользователь не ждал загрузки
    # каталогов из МойСклад (~60 сек без кеша).
    async def _warm_cache() -> None:
        from bot.utils.moysklad import (
            moysklad_client, FOLDER_BOXES, FOLDER_PAPER_U, FOLDER_RIBBONS_SALE,
        )
        steps = [
            ("[cache-warm] коробки (каталог)",   moysklad_client.get_products_in_folder(FOLDER_BOXES)),
            ("[cache-warm] коробки (остатки)",   moysklad_client.get_stocks_for_folder(FOLDER_BOXES)),
            ("[cache-warm] бумага",              moysklad_client.get_products_in_folder(FOLDER_PAPER_U)),
            ("[cache-warm] ленты",               moysklad_client.get_products_in_folder_tree(FOLDER_RIBBONS_SALE)),
        ]
        for label, coro in steps:
            try:
                logger.info("%s...", label)
                await coro
                logger.info("%s — готово", label)
            except Exception as e:  # noqa: BLE001
                logger.warning("%s — ошибка: %s", label, e)

    asyncio.create_task(_warm_cache())

    # Фоновый сканер отвалившихся клиентов (если ABANDONED_CHAT_ID задан)
    from bot.utils.order_persistence import scan_abandoned_loop
    from db.session import async_session
    asyncio.create_task(scan_abandoned_loop(bot, async_session))

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
