"""
Дополнительная диагностика: как правильно фильтровать /entity/product по папке
и где на самом деле хранятся gender/occasion/изображения у реальных товаров.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bot.config import settings  # noqa: E402

DEBUG = ROOT / "data" / "debug"
DEBUG.mkdir(parents=True, exist_ok=True)

BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
HEADERS = {"Authorization": f"Bearer {settings.MOYSKLAD_TOKEN}", "Accept-Encoding": "gzip"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v2")

# из шага 1
FOLDER_IDS = {
    "boxes": "7b74128b-e95b-11ec-0a80-0e3100324a6e",       # Подарочные коробки
    "paper_u": "4d4e5fb8-62f2-11f0-0a80-045c000a6c71",     # Бумага U
    "ribbons_sale": "0b132a27-9472-11f0-0a80-15ee001dd5b1", # Ленты на продажу
    "wrap_diz": "c5a34281-7ff3-11ed-0a80-02790001ba47",    # Диз Упаковка (услуги?)
}


def dump(name: str, data: Any) -> None:
    path = DEBUG / f"{name}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("→ %s (%d bytes)", path.name, path.stat().st_size)


async def raw_get(client: httpx.AsyncClient, url: str) -> dict:
    """GET без автоматического URL-encoding query string."""
    try:
        r = await client.get(url)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        return {"_error": str(e.response.status_code), "_body": e.response.text[:600], "_url": url}
    except Exception as e:  # noqa: BLE001
        return {"_error": str(e), "_url": url}


async def main() -> None:
    async with httpx.AsyncClient(headers=HEADERS, timeout=30) as client:
        # ---------- 1. Попытаться разными фильтрами для папки коробок ----------
        boxes_id = FOLDER_IDS["boxes"]
        folder_href = f"{BASE_URL}/entity/productfolder/{boxes_id}"

        attempts = [
            ("pathName_eq", f"{BASE_URL}/entity/product?filter=pathName=Подарочные коробки&limit=3"),
            ("pathName_like", f"{BASE_URL}/entity/product?filter=pathName~Подарочные&limit=3"),
            ("productfolder_lower", f"{BASE_URL}/entity/product?filter=productfolder={folder_href}&limit=3"),
            ("folder_href", f"{BASE_URL}/entity/product?filter=folder={folder_href}&limit=3"),
            ("group_href", f"{BASE_URL}/entity/product?filter=group={folder_href}&limit=3"),
            ("assortment_filter", f"{BASE_URL}/entity/assortment?filter=productFolder={folder_href}&limit=3"),
            ("assortment_pathname", f"{BASE_URL}/entity/assortment?filter=pathName=Подарочные коробки&limit=3"),
        ]
        results = {}
        for tag, url in attempts:
            resp = await raw_get(client, url)
            total = resp.get("meta", {}).get("size") if isinstance(resp, dict) else None
            rows_n = len(resp.get("rows", []) or []) if isinstance(resp, dict) else 0
            results[tag] = {
                "rows": rows_n,
                "meta_size": total,
                "error": resp.get("_error"),
                "body_excerpt": (resp.get("_body") or "")[:200],
                "url": url,
            }
            log.info("%s → rows=%d, error=%s", tag, rows_n, resp.get("_error"))
            if rows_n > 0:
                # сохраним полный успешный ответ
                dump(f"v2_{tag}_success", resp)

        dump("v2_filter_attempts_summary", results)

        # Найдём первый успешный подход
        winner = None
        for tag, info in results.items():
            if info["rows"] > 0:
                winner = tag
                break
        log.info("ПОБЕДИТЕЛЬ: %s", winner)

        # ---------- 2. Скачать ВСЕ товары без фильтра и пост-отфильтровать ----------
        # Чтобы разобраться где хранится productFolder href, и по атрибутам.
        all_products = await raw_get(client, f"{BASE_URL}/entity/product?limit=100")
        dump("v2_all_products_first100", all_products)

        prods = all_products.get("rows", []) or []
        log.info("Всего товаров (первые 100): %d, meta.size=%s",
                 len(prods), all_products.get("meta", {}).get("size"))

        # Собрать статистику по папкам, куда попадают эти 100 товаров
        folder_hits: Counter = Counter()
        attr_names: Counter = Counter()
        img_shapes = Counter()
        any_images_sample = None
        any_in_boxes = None
        any_in_paper = None
        any_in_ribbons = None

        for p in prods:
            pf = p.get("productFolder") or {}
            pf_href = (pf.get("meta") or {}).get("href", "")
            pf_uuid = pf_href.rsplit("/", 1)[-1] if pf_href else ""
            folder_hits[pf_uuid] += 1

            for a in (p.get("attributes") or []):
                attr_names[a.get("name", "?")] += 1

            imgs = p.get("images") or {}
            img_meta = imgs.get("meta") or {}
            img_shapes[str(sorted(img_meta.keys()))] += 1
            if any_images_sample is None and img_meta.get("size", 0) > 0:
                any_images_sample = p

            if pf_uuid == FOLDER_IDS["boxes"] and any_in_boxes is None:
                any_in_boxes = p
            if pf_uuid == FOLDER_IDS["paper_u"] and any_in_paper is None:
                any_in_paper = p
            if pf_uuid == FOLDER_IDS["ribbons_sale"] and any_in_ribbons is None:
                any_in_ribbons = p

        dump("v2_folder_hits", dict(folder_hits.most_common()))
        dump("v2_attr_names", dict(attr_names.most_common()))
        dump("v2_img_shapes", dict(img_shapes.most_common()))

        log.info("Top папок в первых 100 товарах: %s", folder_hits.most_common(10))
        log.info("Частые атрибуты: %s", attr_names.most_common(10))

        for tag, p in (("box", any_in_boxes), ("paper", any_in_paper), ("ribbon", any_in_ribbons)):
            if p:
                dump(f"v2_sample_in_{tag}", p)
                log.info("Sample %s: article=%s name=%s", tag, p.get("article"), p.get("name"))

        # ---------- 3. Вытащить картинку для любого товара с images.size>0 ----------
        if any_images_sample:
            pid = any_images_sample["id"]
            imgs_full = await raw_get(client, f"{BASE_URL}/entity/product/{pid}/images")
            dump("v2_images_full", imgs_full)
            rows = imgs_full.get("rows") or []
            if rows:
                first_img = rows[0]
                log.info("Image keys: %s", sorted(first_img.keys()))
                log.info("meta.downloadHref: %s", (first_img.get("meta") or {}).get("downloadHref"))
                log.info("miniature.href: %s", (first_img.get("miniature") or {}).get("href"))
                log.info("tiny.href: %s", (first_img.get("tiny") or {}).get("href"))

                # проверим, отдаёт ли downloadHref картинку без авторизации
                dl = (first_img.get("meta") or {}).get("downloadHref")
                if dl:
                    try:
                        r_noauth = await httpx.AsyncClient(timeout=15).get(dl)
                        log.info(
                            "downloadHref без авторизации: status=%s, ctype=%s, len=%s",
                            r_noauth.status_code, r_noauth.headers.get("content-type"),
                            r_noauth.headers.get("content-length"),
                        )
                    except Exception as e:  # noqa: BLE001
                        log.info("downloadHref без авторизации: ошибка %s", e)

                    try:
                        r_auth = await client.get(dl, follow_redirects=False)
                        log.info(
                            "downloadHref c авторизацией: status=%s, location=%s",
                            r_auth.status_code, r_auth.headers.get("location"),
                        )
                    except Exception as e:  # noqa: BLE001
                        log.info("downloadHref c авторизацией: ошибка %s", e)

        # ---------- 4. Попытка: отфильтровать по productFolder через path-based URL ----------
        # Иногда работает такой синтаксис:
        for path_variant in [
            f"{BASE_URL}/entity/product?productFolder={folder_href}&limit=3",
            f"{BASE_URL}/entity/product?filter=productFolder={boxes_id}&limit=3",
        ]:
            resp = await raw_get(client, path_variant)
            rows_n = len(resp.get("rows") or []) if isinstance(resp, dict) else 0
            log.info("PATH %s → rows=%d, err=%s", path_variant[-80:], rows_n, resp.get("_error"))

        # ---------- 5. Услуги с "Диз Упаковка" ----------
        services = await raw_get(client, f"{BASE_URL}/entity/service?limit=100")
        srv_rows = services.get("rows") or []
        wrap_services = [
            s for s in srv_rows
            if (s.get("pathName", "") or "").lower().startswith(("диз упаков", "упаковк"))
        ]
        dump("v2_wrap_services", wrap_services)
        log.info("Сервисы из Диз Упаковка / Упаковка: %d", len(wrap_services))
        for s in wrap_services[:30]:
            sp = s.get("salePrices") or []
            vals = [x.get("value") for x in sp]
            log.info("  %s | %s | %s | salePrices=%s",
                     s.get("pathName"), s.get("article"), s.get("name"), vals)

    print("\n=== DONE v2 ===\nСм. data/debug/v2_*.json\n")


if __name__ == "__main__":
    asyncio.run(main())
