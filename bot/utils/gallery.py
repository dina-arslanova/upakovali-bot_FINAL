"""Универсальная галерея товаров: медиагруппа + клавиатура выбора.

Используется для коробок, бумаги, лент и других товарных позиций —
везде, где нужно показать набор вариантов с картинками и дать клиенту
выбрать.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Callable

from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_SHOWN = 10


def _default_label(p: dict, index: int) -> str:
    """Дефолтный ярлык строки — номер + короткое человеческое имя товара."""
    name = (p.get("display_name") or p.get("name") or "").strip()
    short = name if len(name) <= 40 else name[:37] + "…"
    return f"{index}. {short}"


def _default_description(p: dict, index: int, unit_price: int | None) -> str:
    """Строка в caption (описание под номером): '1. Название — 500 ₽/шт'."""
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
    max_shown: int = DEFAULT_MAX_SHOWN,
    show_trust_master: bool = True,
    show_all_button: bool = True,
    show_price: bool = True,
    prompt_text: str | None = None,
    label_fn: Callable[[dict, int], str] | None = None,
    description_fn: Callable[[dict, int, int], str] | None = None,
    nonstandard_divider_text: str | None = "📦 <b>Нестандартные варианты</b> (размеры уточните у оператора)",
) -> list[dict]:
    """
    Показывает галерею товаров: медиагруппа + инлайн-клавиатура выбора.

    Аргументы:
      products — normalized-items из moysklad (id, name, price, image_url, ...).
                 Товары БЕЗ image_url показываем как текстовую строку без фото.
                 Товары с key 'is_nonstandard'=True показываем в конце под
                 разделителем nonstandard_divider_text.
      title — заголовок галереи (caption у первого фото).
      button_prefix — callback_data формата '{prefix}{uid}'.
      quantity — кол-во заказа, влияет на цену (calculate_price).
      max_shown — сколько товаров показать (остальные скрыты за 'Показать все').
      show_trust_master — добавить кнопку «⏭ Доверяю мастеру».
      show_all_button — добавить кнопку «🔄 Показать все варианты»,
                         если products превышает max_shown.
      prompt_text — текст под галереей, перед клавиатурой.

    Возвращает отображённые товары (чтобы вызывающий код знал, что именно
    сохранять в state и на какие callback-данные реагировать).
    """
    from bot.utils.pricing import calculate_price

    if not products:
        await bot.send_message(chat_id, "Ничего не нашлось по выбранным параметрам.")
        return []

    # Делим на стандартные/нестандартные
    standard = [p for p in products if not p.get("is_nonstandard")]
    nonstandard = [p for p in products if p.get("is_nonstandard")]

    # Рандомный сэмпл для стандартных, если их больше max_shown
    if len(standard) > max_shown:
        shown_standard = random.sample(standard, max_shown)
    else:
        shown_standard = list(standard)

    # Нестандартные — все (обычно их немного), но не раздуваем галерею > 20
    shown_nonstandard = nonstandard[:max_shown]

    shown = shown_standard + shown_nonstandard

    label_fn = label_fn or _default_label
    if description_fn is None:
        if show_price:
            description_fn = _default_description
        else:
            # Без цены: только номер + имя (для бумаги/лент)
            description_fn = lambda p, i, _price: _default_label(p, i)  # noqa: E731

    # ----- Медиагруппа -----
    # Используем BufferedInputFile (bytes), т.к. Telegram не умеет сам скачивать
    # cloud-URL МС (нестандартный порт :8080 → WEBPAGE_MEDIA_EMPTY).
    desc_lines = [title, ""]
    media: list[InputMediaPhoto] = []

    for i, p in enumerate(shown, 1):
        unit_price = calculate_price(p.get("price", 0) or 0, quantity)
        desc_lines.append(description_fn(p, i, int(unit_price)))
        img_bytes = p.get("image_bytes")
        if img_bytes:
            media.append(InputMediaPhoto(
                media=BufferedInputFile(img_bytes, filename=f"{p['id']}.jpg"),
            ))

    # Telegram принимает до 10 картинок в медиагруппе
    media = media[:10]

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
                "send_media_group упал (%s) — fallback: текст + фото по одному",
                e,
            )
            await bot.send_message(chat_id, "\n".join(desc_lines), parse_mode="HTML")
            for i, p in enumerate(shown, 1):
                b = p.get("image_bytes")
                if not b:
                    continue
                try:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=BufferedInputFile(b, filename=f"{p['id']}.jpg"),
                    )
                except Exception as e2:
                    logger.warning(
                        "send_photo не смог отправить %s: %s", p.get("id"), e2,
                    )
    else:
        # Нет ни одной картинки — показываем просто текст
        await bot.send_message(chat_id, "\n".join(desc_lines), parse_mode="HTML")

    # ----- Разделитель для нестандартных -----
    if shown_nonstandard and nonstandard_divider_text:
        await bot.send_message(chat_id, nonstandard_divider_text, parse_mode="HTML")

    # ----- Инлайн-клавиатура (по 2 в ряд) -----
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(shown), 2):
        row: list[InlineKeyboardButton] = []
        for j in range(2):
            idx = i + j
            if idx < len(shown):
                p = shown[idx]
                label = label_fn(p, idx + 1)
                row.append(InlineKeyboardButton(
                    text=label,
                    callback_data=f"{button_prefix}{p['id']}",
                ))
        rows.append(row)

    # Кнопка «Показать все варианты» — полностью на усмотрение вызывающего
    # кода. Раньше здесь был второй guard `len(standard) > max_shown`, но
    # после рефакторинга загрузки картинок вызывающий передаёт УЖЕ обрезанный
    # до max_shown список (products) — и guard всегда срабатывал False,
    # скрывая кнопку даже когда полный пул больше. Теперь доверяем флагу.
    if show_all_button:
        rows.append([InlineKeyboardButton(
            text="🔄 Показать все варианты",
            callback_data=f"{button_prefix}__all__",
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
    return shown
