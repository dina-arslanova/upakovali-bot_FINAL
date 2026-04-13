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
from bot.utils.pricing import load_box_designs_from_file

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

    # Загружаем дизайны коробок из файла
    load_box_designs_from_file()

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

    # Регистрируем роутеры (порядок важен: start → order_flow → fallback)
    dp.include_router(start.router)
    dp.include_router(order_flow.router)
    dp.include_router(fallback.router)

    # Удаляем вебхук (на случай если был установлен) и запускаем polling
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Бот запущен и готов к работе!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
