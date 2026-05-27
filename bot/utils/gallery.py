"""Универсальная галерея товаров: медиагруппа + клавиатура выбора.

Используется для коробок, бумаги, лент — везде, где нужно показать набор
вариантов с картинками и дать клиенту выбрать. Пагинация (кнопка
«Показать ещё дизайны») реализована на стороне вызывающего кода в
order_flow.py; gallery.py только отображает переданный список товаров.
"""

from __future__ import annotations

import logging
from typing import Callable

from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
)

logger = logging.getLogger(__name__)


def _default_label(p: dict, index: int) -> str:
    """Ярлык кнопки: «N. Название»."""
    name = (p.get("display_name") or p.get("name") or "").strip()
    short = name if len(name) <= 40 else name[:37] + "…"
    return f"{index}. {short}"


def _default_description(p: dict, index: int, unit_price: int | None) -> str:
    """Строка в caption: «N. Название — 500 ₽/шт»."""
    from bot.utils.pricing import format_price
    label = _default_label(p, index)
    if unit_price and unit_price > 0:
        return f"{label} — {format_price(unit_price)} ₽/шт"
    return label


async def show_products_gallery(
    bot: Bot,
    chat_id: int,
    products: list[dict],
    title: str,
    button_prefix: str,
    *,
    quantity: int = 1,
    index_offset: int = 0,
    show_trust_master: bool = True,
    show_more_button: bool = False,
    show_price: bool = True,
    prompt_text: str | None = None,
    label_fn: Callable[[dict, int], str] | None = None,
    description_fn: Callable[[dict, int, int], str] | None = None,
    nonstandard_divider_text: str | None = (
        "📦 <b>Нестандартные варианты</b> (размеры уточните у оператора)"
    ),
) -> None:
    """
    Показывает галерею товаров: медиагруппа + инлайн-клавиатура выбора.

    Вызывающий код передаёт УЖЕ отфильтрованный и пагинированный список
    товаров. Функция только отображает его.

    Параметры:
      products          — товары текущей страницы (с image_bytes или без).
      index_offset      — смещение нумерации (0 для стр. 1, 10 для стр. 2 …).
      show_more_button  — показать кнопку «🔄 Показать ещё дизайны».
      show_trust_master — показать кнопку «⏭ Доверяю мастеру».
    """
    from bot.utils.pricing import calculate_price

    if not products:
        await bot.send_message(chat_id, "Ничего не нашлось по выбранным параметрам.")
        return

    standard = [p for p in products if not p.get("is_nonstandard")]
    nonstandard = [p for p in products if p.get("is_nonstandard")]
    shown = standard + nonstandard

    label_fn = label_fn or _default_label
    if description_fn is None:
        if show_price:
            description_fn = _default_description
        else:
            description_fn = lambda p, i, _price: _default_label(p, i)  # noqa: E731

    # ----- Медиагруппа -----
    desc_lines = [title, ""]
    media: list[InputMediaPhoto] = []

    for i, p in enumerate(shown, 1 + index_offset):
        unit_price = calculate_price(p.get("price", 0) or 0, quantity)
        desc_lines.append(description_fn(p, i, int(unit_price)))
        img_bytes = p.get("image_bytes")
        if img_bytes:
            media.append(InputMediaPhoto(
                media=BufferedInputFile(img_bytes, filename=f"{p['id']}.jpg"),
            ))

    media = media[:10]  # Telegram: не более 10 в медиагруппе

    if media:
        media[0] = InputMediaPhoto(
            media=media[0].media,
            caption="\n".join(desc_lines),
            parse_mode="HTML",
        )
        try:
            await bot.send_media_group(chat_id=chat_id, media=media)
        except Exception as e:
            logger.warning(
                "send_media_group упал (%s) — fallback: текст + фото по одному", e,
            )
            await bot.send_message(chat_id, "\n".join(desc_lines), parse_mode="HTML")
            for p in shown:
                b = p.get("image_bytes")
                if not b:
                    continue
                try:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=BufferedInputFile(b, filename=f"{p['id']}.jpg"),
                    )
                except Exception as e2:
                    logger.warning("send_photo %s: %s", p.get("id"), e2)
    else:
        await bot.send_message(chat_id, "\n".join(desc_lines), parse_mode="HTML")

    # ----- Разделитель нестандартных -----
    if nonstandard and nonstandard_divider_text:
        await bot.send_message(chat_id, nonstandard_divider_text, parse_mode="HTML")

    # ----- Инлайн-клавиатура (по 2 в ряд) -----
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(shown), 2):
        row: list[InlineKeyboardButton] = []
        for j in range(2):
            idx = i + j
            if idx < len(shown):
                p = shown[idx]
                label = label_fn(p, idx + 1 + index_offset)
                row.append(InlineKeyboardButton(
                    text=label,
                    callback_data=f"{button_prefix}{p['id']}",
                ))
        rows.append(row)

    if show_more_button:
        rows.append([InlineKeyboardButton(
            text="🔄 Показать ещё варианты",
            callback_data=f"{button_prefix}__more__",
        )])

    if show_trust_master:
        rows.append([InlineKeyboardButton(
            text="⏭ Доверяю мастеру",
            callback_data=f"{button_prefix}__trust__",
        )])

    await bot.send_message(
        chat_id,
        prompt_text or "Выберите вариант:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
