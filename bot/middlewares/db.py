"""Middleware для передачи сессии БД в хендлеры."""

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from db.session import async_session


class DatabaseMiddleware(BaseMiddleware):
    """Middleware, который создаёт сессию БД и передаёт её в хендлер."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        async with async_session() as session:
            data["session"] = session
            return await handler(event, data)
