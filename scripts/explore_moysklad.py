"""
Диагностика структуры данных API Мой склад.

Запуск:
    python -m scripts.explore_moysklad

Результат:
    data/debug/*.json — сырые ответы API
    data/debug/_summary.md — краткое резюме структуры для дальнейшей работы
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import settings  # noqa: E402

DEBUG_DIR = ROOT / "data" / "debug"
DEBUG_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
TIMEOUT = 20

HEADERS = {
    "Authorization": f"Bearer {settings.MOYSKLAD_TOKEN}",
    "Accept-Encoding": "gzip",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("explore")

# Фрагменты имён папок, которые нас интересуют (lowercase, substring match).
FOLDER_HINTS = {
    "boxes": ["подароч", "коробк"],
    "paper": ["бумаг", " u", "бумага u"],
    "ribbons": ["лент"],
    "wrap_service": ["диз", "упаковк"],
    "main": ["основн"],
}


def dump(name: str, data: Any) -> Path:
    path = DEBUG_DIR / f"{name}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("→ %s (%d bytes)", path.name, path.stat().st_size)
    return path


async def get(
    client: httpx.AsyncClient, path: str, params: dict | None = None
) -> dict:
    """
    Мой склад не переваривает URL-encoded `=`/`:` внутри filter-значения
    (возвращает 412). Поэтому строим query-string вручную, без кодирования.
    """
    url = f"{BASE_URL}{path}"
    if params:
        qs_parts = [f"{k}={v}" for k, v in params.items()]
        url = f"{url}?{'&'.join(qs_parts)}"
    try:
        r = await client.get(url)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        body = e.response.text[:800]
        return {"_error": f"{e.response.status_code}", "_body": body, "_url": str(e.request.url)}
    except Exception as e:  # noqa: BLE001
        return {"_error": str(e), "_url": url}


def match_folder(name: str, hints: list[str]) -> bool:
    lname = name.lower()
    return any(h in lname for h in hints)


def classify_folders(folders: list[dict]) -> dict[str, list[dict]]:
    """Сопоставляет папки с нашими категориями по имени."""
    buckets: dict[str, list[dict]] = {k: [] for k in FOLDER_HINTS}
    for f in folders:
        name = f.get("name", "")
        for key, hints in FOLDER_HINTS.items():
            if match_folder(name, hints):
                buckets[key].append(
                    {"id": f.get("id"), "name": name, "pathName": f.get("pathName", "")}
                )
    return buckets


def collect_attribute_names(product: dict) -> list[dict]:
    """Достаёт список атрибутов одного товара: name, type, value."""
    out = []
    for a in product.get("attributes", []) or []:
        out.append(
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "type": a.get("type"),
                "value": a.get("value"),
            }
        )
    return out


async def fetch_images_for(client: httpx.AsyncClient, product: dict) -> dict:
    """Пытается достать картинки товара двумя способами."""
    pid = product.get("id")
    info: dict[str, Any] = {"product_id": pid}

    # Вариант 1: подресурс /images
    if pid:
        imgs = await get(client, f"/entity/product/{pid}/images")
        info["via_subresource"] = imgs

    # Вариант 2: поле images в самом продукте (meta-ссылка)
    img_meta = product.get("images", {})
    info["inline_images_field"] = img_meta

    return info


def first_row(resp: dict) -> dict | None:
    rows = resp.get("rows") if isinstance(resp, dict) else None
    if rows:
        return rows[0]
    return None


async def main() -> None:
    summary_lines: list[str] = []
    append = summary_lines.append

    append("# Мой склад — диагностика структуры данных\n")
    append("Сырые JSON: см. файлы рядом в `data/debug/`.\n\n")

    async with httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT) as client:
        # ---------- 1. PRODUCT FOLDERS ----------
        log.info("[1/7] /entity/productfolder")
        folders_resp = await get(client, "/entity/productfolder", {"limit": 200})
        dump("01_productfolder", folders_resp)

        folders = folders_resp.get("rows", []) or []
        append("## 1. Папки товаров (productfolder)\n")
        append(f"Всего папок: **{len(folders)}**\n\n")
        append("| id | name | pathName |\n|---|---|---|\n")
        for f in folders:
            append(
                f"| `{f.get('id')}` | {f.get('name')} | {f.get('pathName', '')} |\n"
            )
        append("\n")

        buckets = classify_folders(folders)
        append("### Автоподбор папок по имени\n")
        for key, matches in buckets.items():
            append(f"- **{key}**: {json.dumps(matches, ensure_ascii=False)}\n")
        append("\n")

        # ---------- 2. ПРИМЕРЫ ТОВАРОВ ПО ПАПКАМ ----------
        append("## 2. Примеры товаров (по 3 шт. из каждой найденной папки)\n\n")
        sample_product: dict | None = None
        sample_attribute_names: set[str] = set()

        for key, matches in buckets.items():
            if not matches:
                continue
            folder_id = matches[0]["id"]
            folder_name = matches[0]["name"]
            resp = await get(
                client,
                "/entity/product",
                {"filter": f"productFolder=https://api.moysklad.ru/api/remap/1.2/entity/productfolder/{folder_id}", "limit": 3},
            )
            dump(f"02_products_in_{key}", resp)

            append(f"### {key} — «{folder_name}»\n")
            rows = resp.get("rows", []) or []
            append(f"Найдено: {len(rows)} (показаны первые)\n\n")

            for p in rows:
                attrs = collect_attribute_names(p)
                for a in attrs:
                    sample_attribute_names.add(a["name"] or "")
                append(
                    f"- `{p.get('article') or '—'}` — {p.get('name')}\n"
                )
                if attrs:
                    append(f"    - attributes: `{json.dumps(attrs, ensure_ascii=False)}`\n")
                sp = p.get("salePrices", [])
                if sp:
                    compact = [
                        {
                            "value": s.get("value"),
                            "currency": (s.get("currency") or {}).get("meta", {}).get("href", "")[-10:],
                            "priceType_name": (s.get("priceType") or {}).get("name"),
                            "priceType_externalCode": (s.get("priceType") or {}).get("externalCode"),
                        }
                        for s in sp
                    ]
                    append(f"    - salePrices: `{json.dumps(compact, ensure_ascii=False)}`\n")
                if not sample_product:
                    sample_product = p
            append("\n")

        # ---------- 3. УСЛУГИ ----------
        log.info("[3/7] /entity/service")
        services_resp = await get(client, "/entity/service", {"limit": 50})
        dump("03_services", services_resp)

        services = services_resp.get("rows", []) or []
        append("## 3. Услуги (service)\n")
        append(f"Всего: **{len(services)}** (limit=50)\n\n")
        for s in services[:30]:
            name = s.get("name", "")
            art = s.get("article") or "—"
            sp = s.get("salePrices", [])
            price_vals = [x.get("value") for x in sp]
            append(f"- `{art}` — {name} | salePrices={price_vals}\n")
            # попытка вытащить тип упаковки и размер из имени
            wrap_type = None
            if re.search(r"плоск", name, re.IGNORECASE):
                wrap_type = "flat"
            elif re.search(r"куб", name, re.IGNORECASE):
                wrap_type = "cube"
            size_match = re.search(r"(\d+)", name)
            size_val = int(size_match.group(1)) if size_match else None
            append(f"    - parsed: wrap_type={wrap_type}, size={size_val}\n")
        append("\n")

        # ---------- 4. ОДИН ТОВАР ПОЛНОСТЬЮ ----------
        log.info("[4/7] /entity/product/{id} (полный объект)")
        full_product: dict | None = None
        if sample_product and sample_product.get("id"):
            full_product = await get(
                client, f"/entity/product/{sample_product['id']}"
            )
            dump("04_product_full", full_product)
            append("## 4. Один товар полностью\n")
            append(f"Артикул: `{full_product.get('article')}`, name: {full_product.get('name')}\n\n")
            append("Все ключи верхнего уровня:\n")
            append("```\n" + ", ".join(sorted(full_product.keys())) + "\n```\n\n")
        else:
            append("## 4. Один товар полностью\nНе нашли sample_product — пропустили.\n\n")

        # ---------- 5. КАРТИНКИ ТОВАРА ----------
        log.info("[5/7] /entity/product/{id}/images")
        if sample_product:
            imgs_info = await fetch_images_for(client, sample_product)
            dump("05_product_images", imgs_info)
            append("## 5. Картинки товара\n")
            via_sub = imgs_info.get("via_subresource") or {}
            inline = imgs_info.get("inline_images_field") or {}
            rows = via_sub.get("rows") if isinstance(via_sub, dict) else None
            append(f"- подресурс `/images`: rows={len(rows) if rows else 0}\n")
            if rows:
                first = rows[0]
                append("- ключи первого image: " + ", ".join(sorted(first.keys())) + "\n")
                # типичные поля: miniature.href, tiny.href, meta.downloadHref
                mini = (first.get("miniature") or {}).get("href")
                tiny = (first.get("tiny") or {}).get("href")
                meta = first.get("meta") or {}
                append(f"- miniature.href: `{mini}`\n")
                append(f"- tiny.href: `{tiny}`\n")
                append(f"- meta.downloadHref: `{meta.get('downloadHref')}`\n")
                append(f"- meta.href: `{meta.get('href')}`\n")
            append(f"- inline product.images meta: `{json.dumps(inline, ensure_ascii=False)[:300]}`\n\n")

        # ---------- 6. МЕТАДАННЫЕ АТРИБУТОВ ----------
        log.info("[6/7] /entity/product/metadata (характеристики)")
        # attributemetadata устарел, у product-а атрибуты живут в /entity/product/metadata
        meta_resp = await get(client, "/entity/product/metadata")
        dump("06_product_metadata", meta_resp)
        attrs_meta_raw = meta_resp.get("attributes", []) if isinstance(meta_resp, dict) else []
        # у некоторых аккаунтов это просто список строк-ID, у некоторых — dict-ы.
        attrs_meta: list[dict] = [a for a in attrs_meta_raw if isinstance(a, dict)]
        append("## 6. Характеристики товаров (metadata.attributes)\n")
        append(f"Всего: **{len(attrs_meta_raw)}** (dict-ов: {len(attrs_meta)})\n\n")
        if attrs_meta:
            append("| id | name | type |\n|---|---|---|\n")
            for a in attrs_meta:
                append(f"| `{a.get('id')}` | {a.get('name')} | {a.get('type')} |\n")
        else:
            append(
                f"Атрибуты в нестандартном формате, raw:\n```\n"
                f"{json.dumps(attrs_meta_raw, ensure_ascii=False)[:600]}\n```\n"
            )
        append("\n")
        append(
            f"Названия атрибутов, реально встретившиеся в примерах товаров: "
            f"`{sorted(n for n in sample_attribute_names if n)}`\n\n"
        )

        # ---------- 7. ОСТАТКИ ----------
        log.info("[7/7] /report/stock/all и /report/stock/bystore")
        stock_all = await get(client, "/report/stock/all", {"limit": 3})
        dump("07_stock_all", stock_all)
        stock_bystore = await get(client, "/report/stock/bystore", {"limit": 3})
        dump("07_stock_bystore", stock_bystore)

        append("## 7. Остатки\n\n### stock/all (первые 3 строки)\n")
        sa_row = first_row(stock_all)
        if sa_row:
            append("Ключи: " + ", ".join(sorted(sa_row.keys())) + "\n\n")
        else:
            append(f"```\n{json.dumps(stock_all, ensure_ascii=False)[:400]}\n```\n\n")

        append("### stock/bystore (первые 3 строки)\n")
        sb_row = first_row(stock_bystore)
        if sb_row:
            append("Ключи верхнего уровня: " + ", ".join(sorted(sb_row.keys())) + "\n")
            sbs = sb_row.get("stockByStore") or []
            if sbs:
                append(
                    f"stockByStore[0]: `{json.dumps(sbs[0], ensure_ascii=False)}`\n"
                )
                append("Названия складов из ответа:\n")
                for s in sbs:
                    append(f"- `{s.get('name')}` → stock={s.get('stock')}\n")
            append("\n")
        else:
            append(f"```\n{json.dumps(stock_bystore, ensure_ascii=False)[:400]}\n```\n\n")

    # ---------- РЕЗЮМЕ ----------
    summary_path = DEBUG_DIR / "_summary.md"
    summary_path.write_text("".join(summary_lines), encoding="utf-8")
    log.info("✓ Резюме: %s", summary_path)

    # Короткий вывод в консоль
    print("\n=========== SHORT SUMMARY ===========")
    print(f"Всего папок: {len(folders)}")
    for key, matches in buckets.items():
        names = [m["name"] for m in matches]
        print(f"  {key}: {names}")
    print(f"Всего услуг: {len(services)}")
    print(f"Атрибутов товаров в метаданных: {len(attrs_meta)}")
    print(f"Подробно: {summary_path}")
    print("=====================================\n")


if __name__ == "__main__":
    asyncio.run(main())
