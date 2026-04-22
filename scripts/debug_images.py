"""
Проверка того, что происходит с картинками:
1. Какой URL отдаёт get_product_image_url.
2. Можем ли мы сами скачать байты.
3. Что Telegram видит, когда мы даём ему URL.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from bot.config import settings  # noqa: E402
from bot.utils.moysklad import (  # noqa: E402
    FOLDER_PAPER_U,
    FOLDER_RIBBONS_SALE,
    moysklad_client,
)


async def inspect(label: str, folder_id: str) -> None:
    print(f"\n========== {label} ==========")
    products = await moysklad_client.get_products_in_folder(folder_id)
    sample = [p for p in products if p.get("has_image")][:3]
    print(f"Всего {len(products)}, с картинками: {sum(1 for p in products if p['has_image'])}")
    print(f"Проверяем первые {len(sample)}:")

    for p in sample:
        print(f"\n=== {p['name']!r} ===")
        print(f"  id = {p['id']}")
        print(f"  type = {p['type']}")
        print(f"  has_image = {p['has_image']}")
        print(f"  images_href = {p['images_href']}")

        raw = await moysklad_client._http_get(p["images_href"])
        rows = raw.get("rows") or []
        if not rows:
            print("  ⚠ images.rows пусто")
            continue

        first = rows[0]
        download = (first.get("meta") or {}).get("downloadHref")
        tiny = (first.get("tiny") or {}).get("href")
        mini = (first.get("miniature") or {}).get("href")
        print(f"  downloadHref: {download}")
        print(f"  tiny.href:    {tiny}")
        print(f"  miniature:    {mini}")

        cloud = None
        if download:
            r = await moysklad_client._http_get_follow(download)
            if r and r.status_code in (301, 302, 303, 307, 308):
                cloud = r.headers.get("location")
        print(f"  cloud URL via 302: {(cloud or '')[:120]}")

        # Проверяем со стороны httpx: отдаст ли cloud URL настоящую картинку?
        if cloud:
            try:
                async with httpx.AsyncClient(timeout=20) as http:
                    r2 = await http.get(cloud)
                    print(
                        f"  httpx GET cloud: status={r2.status_code} "
                        f"ctype={r2.headers.get('content-type')} "
                        f"len={r2.headers.get('content-length')}"
                    )
            except Exception as e:  # noqa: BLE001
                print(f"  httpx GET cloud ERR: {e}")

        # И через нашу функцию — что возвращается
        url = await moysklad_client.get_product_image_url(p)
        print(f"  get_product_image_url → {(url or 'None')[:120]}")


async def main() -> None:
    await inspect("БУМАГА U", FOLDER_PAPER_U)
    await inspect("ЛЕНТЫ НА ПРОДАЖУ", FOLDER_RIBBONS_SALE)


if __name__ == "__main__":
    asyncio.run(main())
