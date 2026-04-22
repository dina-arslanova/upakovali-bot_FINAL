"""
Третий проход диагностики: заполняем оставшиеся белые пятна.
- список складов (/entity/store)
- товары в папках Бумага U, Диз Упаковка
- проверка tiny.href картинки без авторизации
- поиск атрибутов «Мужчине/Девушке/Ребенку/День рождения/...» в разных папках
- проверяем — у коробок есть ли хотя бы у некоторых article
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bot.config import settings  # noqa: E402

DEBUG = ROOT / "data" / "debug"
BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
HEADERS = {"Authorization": f"Bearer {settings.MOYSKLAD_TOKEN}", "Accept-Encoding": "gzip"}

FOLDER_BOXES = "7b74128b-e95b-11ec-0a80-0e3100324a6e"
FOLDER_PAPER_U = "4d4e5fb8-62f2-11f0-0a80-045c000a6c71"
FOLDER_RIBBONS_SALE = "0b132a27-9472-11f0-0a80-15ee001dd5b1"
FOLDER_WRAP_DIZ = "c5a34281-7ff3-11ed-0a80-02790001ba47"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v3")


def dump(name: str, data: Any) -> None:
    (DEBUG / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log.info("→ %s.json", name)


async def raw_get(client: httpx.AsyncClient, url: str) -> dict:
    try:
        r = await client.get(url)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        return {"_error": str(e.response.status_code), "_body": e.response.text[:400], "_url": url}
    except Exception as e:  # noqa: BLE001
        return {"_error": str(e), "_url": url}


def folder_url(folder_id: str) -> str:
    return f"{BASE_URL}/entity/productfolder/{folder_id}"


async def fetch_folder_products(
    client: httpx.AsyncClient, folder_id: str, limit: int = 500
) -> list[dict]:
    """Тащим все товары из папки постранично через ?productFolder=<href>."""
    collected: list[dict] = []
    offset = 0
    page = 100
    while True:
        url = (
            f"{BASE_URL}/entity/product"
            f"?productFolder={folder_url(folder_id)}"
            f"&limit={page}&offset={offset}"
        )
        r = await raw_get(client, url)
        rows = r.get("rows") or []
        collected.extend(rows)
        size = (r.get("meta") or {}).get("size", 0)
        offset += len(rows)
        if len(rows) < page or offset >= min(size, limit):
            break
        if len(collected) >= limit:
            break
    return collected


def summarize_products(products: list[dict]) -> dict:
    """Считаем распределение атрибутов, артикулов, картинок, извлекаем размеры."""
    attr_true_hits: Counter = Counter()  # какие boolean-атрибуты действительно true
    attr_any_hits: Counter = Counter()   # какие атрибуты вообще встречаются
    with_article = 0
    with_code = 0
    with_images = 0
    dim_patterns: Counter = Counter()

    for p in products:
        if p.get("article"):
            with_article += 1
        if p.get("code"):
            with_code += 1
        imgs = p.get("images") or {}
        if (imgs.get("meta") or {}).get("size", 0) > 0:
            with_images += 1
        for a in (p.get("attributes") or []):
            nm = a.get("name") or "?"
            attr_any_hits[nm] += 1
            if a.get("type") == "boolean" and a.get("value") is True:
                attr_true_hits[nm] += 1
        # размеры: ищем в имени варианты типа "20х30х15", "Куб 20", "Плоск - 30", "50 см"
        name = p.get("name") or ""
        if re.search(r"\d+[xх×*]\d+[xх×*]\d+", name):
            dim_patterns["3-axis (NxNxN)"] += 1
        if re.search(r"куб[а-я\s]*\d+", name, re.IGNORECASE):
            dim_patterns["'Куб N'"] += 1
        if re.search(r"плоск[а-я\s-]*\d+", name, re.IGNORECASE):
            dim_patterns["'Плоск N'"] += 1
        if re.search(r"\b\d{2,3}\s*см\b", name, re.IGNORECASE):
            dim_patterns["'N см'"] += 1

    return {
        "total": len(products),
        "with_article": with_article,
        "with_code": with_code,
        "with_images": with_images,
        "attr_any_hits_top10": dict(attr_any_hits.most_common(10)),
        "attr_true_hits_top10": dict(attr_true_hits.most_common(10)),
        "dim_patterns": dict(dim_patterns.most_common()),
    }


async def check_tiny_public(tiny_url: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(tiny_url)
            return {
                "status": r.status_code,
                "ctype": r.headers.get("content-type"),
                "len": r.headers.get("content-length"),
            }
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


async def main() -> None:
    async with httpx.AsyncClient(headers=HEADERS, timeout=30) as client:
        # ---------- 1. Все склады ----------
        stores = await raw_get(client, f"{BASE_URL}/entity/store?limit=100")
        dump("v3_stores", stores)
        srows = stores.get("rows") or []
        log.info("Складов: %d", len(srows))
        for s in srows:
            log.info("  %s | id=%s | archived=%s", s.get("name"), s.get("id"), s.get("archived"))

        # ---------- 2. Товары по папкам ----------
        folders = {
            "boxes": FOLDER_BOXES,
            "paper_u": FOLDER_PAPER_U,
            "ribbons_sale": FOLDER_RIBBONS_SALE,
            "wrap_diz": FOLDER_WRAP_DIZ,
        }
        summaries = {}
        samples = {}
        for key, fid in folders.items():
            log.info("Тянем папку %s (%s)", key, fid)
            prods = await fetch_folder_products(client, fid, limit=400)
            dump(f"v3_folder_{key}_all", prods[:50])  # первые 50 ради размера
            summaries[key] = summarize_products(prods)
            # Сэмпл с картинкой и с названием, где видим размер
            sample = next(
                (
                    p for p in prods
                    if (p.get("images") or {}).get("meta", {}).get("size", 0) > 0
                ),
                prods[0] if prods else None,
            )
            samples[key] = {
                "article": sample.get("article") if sample else None,
                "code": sample.get("code") if sample else None,
                "name": sample.get("name") if sample else None,
                "pathName": sample.get("pathName") if sample else None,
                "id": sample.get("id") if sample else None,
                "attributes": sample.get("attributes") if sample else None,
                "salePrices_first": (
                    (sample.get("salePrices") or [{}])[0] if sample else None
                ),
            }
        dump("v3_folder_summaries", summaries)
        dump("v3_folder_samples", samples)

        # ---------- 3. Картинка — tiny без авторизации ----------
        # Берём первую доступную картинку из sample коробки.
        box_sample_id = samples.get("boxes", {}).get("id")
        if box_sample_id:
            imgs = await raw_get(client, f"{BASE_URL}/entity/product/{box_sample_id}/images")
            rows = imgs.get("rows") or []
            if rows:
                first = rows[0]
                tiny = (first.get("tiny") or {}).get("href")
                mini = (first.get("miniature") or {}).get("href")
                log.info("tiny.href: %s", tiny)
                log.info("miniature.href: %s", mini)
                tiny_res = await check_tiny_public(tiny) if tiny else None
                log.info("tiny без auth: %s", tiny_res)
                # без auth для miniature
                if mini:
                    try:
                        async with httpx.AsyncClient(timeout=15) as c:
                            rm = await c.get(mini)
                            log.info("miniature без auth: status=%s ctype=%s",
                                     rm.status_code, rm.headers.get("content-type"))
                    except Exception as e:  # noqa: BLE001
                        log.info("miniature без auth err: %s", e)

                dump("v3_image_check", {
                    "tiny_href": tiny,
                    "miniature_href": mini,
                    "tiny_public_result": tiny_res,
                    "image_object": first,
                })

        # ---------- 4. Проверка: сколько коробок имеют article ----------
        # (уже в summaries, но выделим отдельно)
        print("\n=========== ИТОГ v3 ===========")
        print(f"Складов: {len(srows)}")
        for s in srows:
            print(f"  {s.get('name')!r} (archived={s.get('archived')})")
        print()
        for key, summ in summaries.items():
            print(f"--- {key}: total={summ['total']}, with_article={summ['with_article']}, "
                  f"with_code={summ['with_code']}, with_images={summ['with_images']}")
            print(f"    attr_any top10: {summ['attr_any_hits_top10']}")
            print(f"    attr_true top10: {summ['attr_true_hits_top10']}")
            print(f"    dim_patterns: {summ['dim_patterns']}")
        print("==================================\n")


if __name__ == "__main__":
    asyncio.run(main())
