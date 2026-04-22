"""
v4: правильная фильтрация через /entity/assortment?filter=productFolder=<href>
(единственный способ, что действительно отдаёт товары нужной папки).
+ проверяем альтернативные варианты для product.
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

FOLDERS = {
    "boxes": "7b74128b-e95b-11ec-0a80-0e3100324a6e",
    "paper_u": "4d4e5fb8-62f2-11f0-0a80-045c000a6c71",
    "ribbons_sale": "0b132a27-9472-11f0-0a80-15ee001dd5b1",
    "wrap_diz": "c5a34281-7ff3-11ed-0a80-02790001ba47",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v4")


def dump(name: str, data: Any) -> None:
    (DEBUG / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def raw_get(client: httpx.AsyncClient, url: str) -> dict:
    try:
        r = await client.get(url)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        return {"_error": str(e.response.status_code), "_body": e.response.text[:400]}
    except Exception as e:  # noqa: BLE001
        return {"_error": str(e)}


async def fetch_assortment_by_folder(
    client: httpx.AsyncClient, folder_id: str, page: int = 500
) -> list[dict]:
    """
    Тянем ВСЁ из папки через assortment?filter=productFolder=<href>.
    Пагинация до конца.
    """
    href = f"{BASE_URL}/entity/productfolder/{folder_id}"
    collected: list[dict] = []
    offset = 0
    while True:
        url = (
            f"{BASE_URL}/entity/assortment"
            f"?filter=productFolder={href}"
            f"&limit={page}&offset={offset}"
        )
        r = await raw_get(client, url)
        rows = r.get("rows") or []
        collected.extend(rows)
        size = (r.get("meta") or {}).get("size", 0)
        offset += len(rows)
        if len(rows) < page or offset >= size:
            break
    return collected


def parse_dims_from_name(name: str) -> dict | None:
    """
    Извлекает размеры из названия товара.
    Примеры:
      "Короб подарочный Куб 20 Pink Cube" → size=20, shape=cube
      "Короб 30x20x15 ..." → L=30, W=20, H=15
      "Плоск - 30" → size=30, shape=flat
      "Куб - 50" → size=50, shape=cube
    """
    if not name:
        return None
    n = name.strip()

    # 1) LxWxH
    m = re.search(r"(\d+)\s*[xх×*]\s*(\d+)\s*[xх×*]\s*(\d+)", n, re.IGNORECASE)
    if m:
        return {
            "kind": "lwh",
            "length": int(m.group(1)),
            "width": int(m.group(2)),
            "height": int(m.group(3)),
        }

    # 2) "Куб - NN" или "Куб NN"
    m = re.search(r"куб\s*[-]?\s*(\d+)", n, re.IGNORECASE)
    if m:
        s = int(m.group(1))
        return {"kind": "cube", "size": s, "length": s, "width": s, "height": s}

    # 3) "Плоск - NN" или "Плоский NN"
    m = re.search(r"плоск\w*\s*[-]?\s*(\d+)", n, re.IGNORECASE)
    if m:
        s = int(m.group(1))
        return {"kind": "flat", "size": s}

    # 4) одиночное "NN см"
    m = re.search(r"(\d{2,3})\s*см", n, re.IGNORECASE)
    if m:
        return {"kind": "one_dim", "size": int(m.group(1))}

    return None


def summarize(products: list[dict], label: str) -> dict:
    with_article = sum(1 for p in products if p.get("article"))
    with_code = sum(1 for p in products if p.get("code"))
    with_images = sum(
        1 for p in products
        if (p.get("images") or {}).get("meta", {}).get("size", 0) > 0
    )
    attr_true: Counter = Counter()
    attr_any: Counter = Counter()
    dim_kinds: Counter = Counter()
    no_dim_examples: list[str] = []
    for p in products:
        for a in p.get("attributes") or []:
            attr_any[a.get("name", "?")] += 1
            if a.get("type") == "boolean" and a.get("value") is True:
                attr_true[a.get("name", "?")] += 1
        dims = parse_dims_from_name(p.get("name") or "")
        if dims:
            dim_kinds[dims.get("kind")] += 1
        else:
            dim_kinds["none"] += 1
            if len(no_dim_examples) < 5:
                no_dim_examples.append(p.get("name", ""))
    return {
        "label": label,
        "total": len(products),
        "types": dict(Counter(p.get("meta", {}).get("type") for p in products)),
        "with_article": with_article,
        "with_code": with_code,
        "with_images": with_images,
        "attr_any_top15": dict(attr_any.most_common(15)),
        "attr_true_top15": dict(attr_true.most_common(15)),
        "dim_kinds": dict(dim_kinds),
        "no_dim_examples": no_dim_examples,
    }


async def main() -> None:
    async with httpx.AsyncClient(headers=HEADERS, timeout=40) as client:
        all_summaries = {}
        samples_for_gallery = {}

        for key, fid in FOLDERS.items():
            log.info("=== %s (%s)", key, fid)
            prods = await fetch_assortment_by_folder(client, fid)
            log.info("  получено: %d", len(prods))

            dump(f"v4_{key}_first20", prods[:20])

            summary = summarize(prods, key)
            all_summaries[key] = summary
            log.info("  %s", json.dumps(summary, ensure_ascii=False)[:500])

            # Sample: сырой первый товар + товар с картинкой и с разобранным размером
            with_all = next(
                (p for p in prods
                 if p.get("images", {}).get("meta", {}).get("size", 0) > 0
                 and parse_dims_from_name(p.get("name", ""))),
                None,
            )
            samples_for_gallery[key] = {
                "raw_first": prods[0] if prods else None,
                "good_example": with_all,
                "good_example_dims": parse_dims_from_name((with_all or {}).get("name", "")),
            }

        dump("v4_all_summaries", all_summaries)
        dump("v4_samples_for_gallery", samples_for_gallery)

        # Цена продажи в сэмплах
        print("\n=========== v4 SUMMARY ===========")
        for key, s in all_summaries.items():
            print(f"\n=== {key} ===")
            print(f"  всего: {s['total']}")
            print(f"  типы: {s['types']}")
            print(f"  с article: {s['with_article']}  с code: {s['with_code']}  с картинкой: {s['with_images']}")
            print(f"  attr_any top: {list(s['attr_any_top15'].items())[:8]}")
            print(f"  attr_true top: {list(s['attr_true_top15'].items())[:8]}")
            print(f"  размеры из имени: {s['dim_kinds']}")
            if s['no_dim_examples']:
                print(f"  без размера, примеры: {s['no_dim_examples'][:3]}")
            g = samples_for_gallery[key].get("good_example") or {}
            if g:
                sp = (g.get("salePrices") or [{}])[0]
                print(f"  пример товара: name={g.get('name')!r}")
                print(f"    article={g.get('article')}  id={g.get('id')}")
                print(f"    salePrices[0].value={sp.get('value')} ({sp.get('priceType', {}).get('name')})")
                print(f"    dims={samples_for_gallery[key].get('good_example_dims')}")
        print("===================================")


if __name__ == "__main__":
    asyncio.run(main())
