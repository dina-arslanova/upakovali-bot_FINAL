"""Фолбэк-хендлер: перехват всех сообщений вне FSM → GPT-4o."""

import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from bot.keyboards.reply import get_free_chat_keyboard, get_price_result_keyboard
from bot.states.order import OrderStates
from bot.utils.gpt import gpt_client
from db.models import MessageLog, MessageRole

logger = logging.getLogger(__name__)

router = Router(name="fallback")


@router.message(OrderStates.free_chat)
async def handle_free_chat(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession,
) -> None:
    """Обработка сообщений в режиме свободного диалога (GPT-4o)."""
    user_text = message.text or ""
    if not user_text.strip():
        return

    await _log_message(session, message.from_user.id, MessageRole.USER, user_text)
    # Показываем клиенту «бот печатает...» пока GPT думает (запрос может
    # занять до 16+ сек при сетевых проблемах OpenAI).
    from bot.handlers.order_flow import _keep_typing
    from aiogram.enums import ChatAction
    async with _keep_typing(bot, message.chat.id, ChatAction.TYPING):
        response = await gpt_client.chat(message.from_user.id, user_text)
    await _log_message(session, message.from_user.id, MessageRole.ASSISTANT, response)

    # Если есть незавершённый заказ — показываем кнопки возврата к нему
    data = await state.get_data()
    has_order = data.get("packaging_option") is not None
    keyboard = get_price_result_keyboard() if has_order else get_free_chat_keyboard()
    await message.answer(response, reply_markup=keyboard)


@router.message()
async def handle_unknown(
    message: Message, state: FSMContext, bot: Bot, session: AsyncSession,
) -> None:
    """Перехват всех остальных сообщений — отправляем в GPT-4o."""
    user_text = message.text or ""
    if not user_text.strip():
        return

    await _log_message(session, message.from_user.id, MessageRole.USER, user_text)
    from bot.handlers.order_flow import _keep_typing
    from aiogram.enums import ChatAction
    async with _keep_typing(bot, message.chat.id, ChatAction.TYPING):
        response = await gpt_client.chat(message.from_user.id, user_text)
    await _log_message(session, message.from_user.id, MessageRole.ASSISTANT, response)

    await message.answer(response, reply_markup=get_free_chat_keyboard())


@router.callback_query(F.data == "escalate_with_question")
async def on_escalate_with_question(callback: CallbackQuery, bot: Bot) -> None:
    """
    Клиент в свободном чате нажал «Связаться со специалистом».
    Уведомляем оператора с последними сообщениями клиента из истории GPT.
    """
    await callback.answer()
    # Локальный импорт — избегаем циклической зависимости fallback ↔ start.
    from bot.handlers.start import notify_operator_with_question

    recent_questions = gpt_client.get_recent_user_messages(callback.from_user.id, n=3)
    await notify_operator_with_question(bot, callback.from_user, recent_questions)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(
        "👨‍💼 Передал ваш вопрос специалисту! Он свяжется с вами в ближайшее время.\n\n"
        "Мы работаем с 10:00 до 20:00 ежедневно."
    )


async def _log_message(
    session: AsyncSession,
    user_id: int,
    role: MessageRole,
    content: str,
) -> None:
    """Сохраняет сообщение в лог messages_log."""
    try:
        log_entry = MessageLog(
            telegram_user_id=user_id,
            role=role,
            content=content,
        )
        session.add(log_entry)
        await session.commit()
    except Exception as e:
        logger.error("Ошибка при логировании сообщения: %s", e)
