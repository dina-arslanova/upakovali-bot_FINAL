"""Middleware: обновляет last_activity_at у активного черновика клиента.

Зачем: пока клиент в каком-то FSM-состоянии и что-то делает (даже если
state не меняется — например, пишет нераспознанные размеры), сканер
отвалившихся не должен помечать его как «отвалившегося».

Запускается ПОСЛЕ хендлера, чтобы зацепить и тот случай, когда хендлер
сам создал черновик (через upsert_draft_step).
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.types import TelegramObject

from bot.utils.order_persistence import bump_activity

logger = logging.getLogger(__name__)


class ActivityTrackingMiddleware(BaseMiddleware):
    """Бьёт last_activity_at после каждого сообщения/клика клиента."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # Сначала отрабатывает сам хендлер (он мог создать/обновить draft)
        result = await handler(event, data)
        # Потом — лёгкий апдейт last_activity_at, если черновик есть в FSM
        state: FSMContext | None = data.get("state")
        if state is not None:
            try:
                state_data = await state.get_data()
                draft_id = state_data.get("draft_order_id")
                if draft_id:
                    await bump_activity(draft_id)
            except Exception as e:  # noqa: BLE001
                logger.debug("[activity-mw] ошибка: %s", e)
        return result
