"""Диагностика папки коробок и эталонной коробки FOREST GREEN."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.utils.moysklad import (  # noqa: E402
    BASE_URL,
    FOLDER_BOXES,
    moysklad_client,
    parse_dims_from_name,
)


async def main() -> None:
    print(f"FOLDER_BOXES = {FOLDER_BOXES}\n")

    # 1. Все папки с "короб" / "коробк" в имени
    resp = await moysklad_client._http_get(f"{BASE_URL}/entity/productfolder?limit=1000")
    folders = resp.get("rows") or []
    box_folders = [
        f for f in folders
        if "короб" in (f.get("name") or "").lower()
    ]
    print(f"=== Папки с «короб*» в имени ({len(box_folders)}): ===")
    for f in box_folders:
        pf = (f.get("productFolder") or {}).get("meta", {}).get("href", "")
        parent_id = pf.rsplit("/", 1)[-1] if pf else "-"
        mark = " ← ТЕКУЩАЯ" if f["id"] == FOLDER_BOXES else ""
        print(f"  id={f['id']}  name={f.get('name')!r}  path={f.get('pathName')!r}  parent={parent_id}{mark}")

    # 2. Эталонная коробка по артикулу 100820245
    print("\n=== Поиск эталонной коробки art=100820245 ===")
    url = f"{BASE_URL}/entity/assortment?filter=article=100820245&limit=5"
    r = await moysklad_client._http_get(url)
    rows = r.get("rows") or []
    if not rows:
        print("  НЕ НАЙДЕНА")
    for it in rows:
        pf = (it.get("productFolder") or {}).get("meta", {}).get("href", "")
        folder_id = pf.rsplit("/", 1)[-1] if pf else "-"
        print(f"  name={it.get('name')!r}")
        print(f"    code={it.get('code')}  article={it.get('article')}")
        print(f"    pathName={it.get('pathName')!r}")
        print(f"    productFolder.id={folder_id}")
        salePrices = it.get("salePrices") or []
        for sp in salePrices[:3]:
            pt = sp.get("priceType") or {}
            print(f"    price[{pt.get('name')!r}] = {sp.get('value')}")

    # 3. Первые коробки из текущей FOLDER_BOXES
    print(f"\n=== Первые 5 коробок из FOLDER_BOXES={FOLDER_BOXES} ===")
    boxes = await moysklad_client.get_products_in_folder(FOLDER_BOXES)
    for b in boxes[:5]:
        d = b.get("dimensions") or {}
        print(f"  {b['name']!r}")
        print(f"    type={b['type']}  code={b['code']}  article={b['article']}")
        print(f"    dims={d}  price={b['price']}")

    # 4. Искать FOREST GREEN среди всех коробок папки
    print(f"\n=== Поиск 'FOREST GREEN' и 'art=100820245' в FOLDER_BOXES ({len(boxes)} items) ===")
    hits_by_name = [b for b in boxes if "FOREST GREEN" in (b.get("name") or "").upper()]
    hits_by_art = [b for b in boxes if (b.get("article") or "") == "100820245"]
    print(f"По имени FOREST GREEN: {len(hits_by_name)}")
    for b in hits_by_name[:5]:
        print(f"  {b['name']!r} art={b['article']} code={b['code']} dims={b['dimensions']}")
    print(f"По артикулу 100820245: {len(hits_by_art)}")
    for b in hits_by_art[:5]:
        print(f"  {b['name']!r} art={b['article']} code={b['code']} dims={b['dimensions']}")


if __name__ == "__main__":
    asyncio.run(main())
