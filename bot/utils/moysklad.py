"""Клиент API Мой склад — все товары, услуги, остатки и картинки берём отсюда.

Ключевые особенности аккаунта upakovali.online:
- фильтрация товаров по папке работает только через /entity/assortment?filter=productFolder=<href>
  (для /entity/product поле productFolder возвращает 412);
- query-string НЕЛЬЗЯ URL-кодировать — МС не переваривает %3D в filter-значении;
- уникальный ключ товара = (code, article); у многих товаров article = null,
  поэтому code — единственный общий идентификатор пользовательского уровня.
  id (UUID) используем только для внутренних API-вызовов;
- «Плющиха» в MС называется `UPAKOVALI.ONLINE`, маппим в коде;
- размеры коробок и услуг берём из названия (в БД МС отдельного поля нет).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import httpx

from bot.config import settings
from bot.utils.formatting import clean_product_name

logger = logging.getLogger(__name__)

# --- Общие константы ---

BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
API_TIMEOUT = 30
STOCK_UNKNOWN = -1
PRICE_UNKNOWN = 0.0
CACHE_TTL = 1800          # 30 минут — списки товаров/папок (ассортимент меняется редко)
SERVICES_CACHE_TTL = 60   # 1 минута — услуги упаковки меняют цену чаще
STOCK_CACHE_TTL = 60      # 1 минута — остатки; баланс между свежестью и скоростью
MAX_CONCURRENT_REQUESTS = 3

# «Цена продажи» — externalCode priceType. Другие (Озон, WB, опт) игнорируем.
PRICE_TYPE_SALE_EXT = "cbcf493b-55bc-11d9-848a-00112f43529a"

# --- ID папок (получены скриптом scripts/explore_moysklad.py) ---

FOLDER_BOXES = "7b74128b-e95b-11ec-0a80-0e3100324a6e"        # Подарочные коробки
FOLDER_PAPER_U = "b2af4aa2-b482-11ed-0a80-0db30037a561"      # Бумага U (24 товара)
# Ленты на продажу (путь: Основные товары/Ленты на продажу) — содержит
# подпапки «Атлас», «Репс» с конкретными цветами. Товары забираем вместе с
# подпапками через get_products_in_folder_tree.
FOLDER_RIBBONS_SALE = "fe34441d-4c33-11f0-0a80-0259000c9bfb"
FOLDER_WRAP_DIZ = "c6bec9f1-7ff3-11ed-0a80-02790001baea"     # Диз Упаковка (услуги)
FOLDER_WRAP_ALT = "c5a34281-7ff3-11ed-0a80-02790001ba47"     # Упаковка (fallback)

# kind для clean_product_name (влияет только на отображение)
FOLDER_KIND = {
    FOLDER_BOXES: "box",
    FOLDER_PAPER_U: "paper",
    FOLDER_RIBBONS_SALE: "ribbon",
    FOLDER_WRAP_DIZ: "wrap",
}

# --- Имена складов в МС и как их показывать пользователю ---

WAREHOUSE_DISPLAY = {
    "UPAKOVALI - Taganka": "Таганка",
    "UPAKOVALI.ONLINE": "Плющиха",
}

# --- Имена атрибутов в МС для фильтрации ---

GENDER_ATTR_NAMES = {
    "male": "Мужчине",
    "female": "Девушке",
    "child": "Ребенку",
}

# occasion key (значение FSM) → имя атрибута в МС. Все поводы из клавиатуры
# клиента должны быть тут, иначе фильтр молча уходит в "Другое" и показывает
# случайную бумагу — именно из-за этого «Мужчине + Валентинов день» давал
# котов в шапках вместо валентинок.
OCCASION_ATTR_NAMES = {
    "Свадьба": "Свадьба",
    "Новый год": "Новый год",
    "Корпоратив": "Корпоратив",
    "День рождения": "День рождения",
    "Рождение ребёнка": "Рождение ребёнка",
    "Валентинов день": "Валентинов день",
    "Выпускной": "Выпускной",
}
OCCASION_FALLBACK_ATTR = "Другое"
# Все имена атрибутов-поводов, которые есть в МС — нужно для детекта
# «универсальной» бумаги (без единого выставленного повода).
ALL_OCCASION_ATTRS = set(OCCASION_ATTR_NAMES.values()) | {OCCASION_FALLBACK_ATTR}
ALL_GENDER_ATTRS = set(GENDER_ATTR_NAMES.values())

# --- Регулярки для парсинга размеров/типа упаковки из имени ---

# Размеры: поддерживаем дробные с запятой/точкой («33*24,5*3», «45*35*16,5»).
_RE_LWH = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*[xх×*]\s*(\d+(?:[.,]\d+)?)\s*[xх×*]\s*(\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)
_RE_CUBE = re.compile(r"(?:куб\w*|cube)\s*[-]?\s*(\d+)", re.IGNORECASE)
_RE_FLAT = re.compile(r"плоск\w*\s*[-]?\s*(\d+)", re.IGNORECASE)


def _to_num(s: str) -> int:
    """«24,5» → 24, «16» → 16. Для габаритов округляем вниз (унифицируем до int)."""
    return int(float(s.replace(",", ".")))


def parse_dims_from_name(name: str) -> dict | None:
    """
    Извлекает размеры из названия товара/услуги МС.
    Возвращает:
      {"kind": "lwh"|"cube"|"flat", "length": int, "width": int, "height": int}
    Для flat высота не известна заранее — возвращаем 0.
    """
    if not name:
        return None
    m = _RE_LWH.search(name)
    if m:
        return {
            "kind": "lwh",
            "length": _to_num(m.group(1)),
            "width": _to_num(m.group(2)),
            "height": _to_num(m.group(3)),
        }
    m = _RE_CUBE.search(name)
    if m:
        s = int(m.group(1))
        return {"kind": "cube", "length": s, "width": s, "height": s}
    m = _RE_FLAT.search(name)
    if m:
        s = int(m.group(1))
        return {"kind": "flat", "length": s, "width": s, "height": 0}
    return None


def build_unique_key(code: str | None, article: str | None) -> str:
    """Уникальный ключ товара в человекочитаемом виде: 'code|article' либо 'code'."""
    if article:
        return f"{(code or '').strip()}|{article.strip()}"
    return (code or "").strip()


def _has_full_dimensions(item: dict) -> bool:
    """True, если у товара заполнены все три стороны (все > 0)."""
    dims = item.get("dimensions") or {}
    if dims.get("kind") not in ("lwh", "cube"):
        return False
    try:
        l = float(dims.get("length") or 0)
        w = float(dims.get("width") or 0)
        h = float(dims.get("height") or 0)
    except (TypeError, ValueError):
        return False
    return l > 0 and w > 0 and h > 0


# ---------------------------------------------------------------
#                       КЛИЕНТ
# ---------------------------------------------------------------


class MoyskladClient:
    def __init__(self) -> None:
        self._token = settings.MOYSKLAD_TOKEN
        self._headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept-Encoding": "gzip",
        }
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        # Семафор для скачивания байт картинок (CDN/cloud). 8 позволяет быстро
        # загружать галерею из 10 картинок без очереди.
        self._image_semaphore = asyncio.Semaphore(8)
        # Отдельный семафор для запросов метаданных картинок (/images endpoint).
        self._image_meta_semaphore = asyncio.Semaphore(8)
        # Переиспользуемые HTTP-клиенты — один общий TLS-пул на весь процесс.
        # Создавать новый AsyncClient на каждый запрос = TLS handshake ~1-2 с
        # × 10 картинок = 10-20 с лишней задержки.
        _img_limits = httpx.Limits(max_connections=20, max_keepalive_connections=20)
        # Основной клиент: Bearer + follow_redirects=True.
        # Используется для downloadHref (следует редиректу на CDN),
        # miniature и /images-метаданных.
        self._img_client_auth = httpx.AsyncClient(
            headers=self._headers, follow_redirects=True,
            timeout=30, limits=_img_limits,
        )
        # Без авторизации: для tiny (публичный CDN).
        self._img_client_noauth = httpx.AsyncClient(
            follow_redirects=True, timeout=30, limits=_img_limits,
        )

        # Кеши с TTL
        self._cache_products: dict[str, tuple[list[dict], float]] = {}   # folder_id → ([prod], ts)
        self._cache_wrap_services: tuple[list[dict], float] | None = None
        # Кеш остатков: folder_id → ({item_id: {...}}, ts). TTL = STOCK_CACHE_TTL.
        self._cache_stock: dict[str, tuple[dict[str, dict], float]] = {}
        # Кеш картинок: product_id → (url|None, ts)
        self._cache_image: dict[str, tuple[str | None, float]] = {}
        # Кеш байт картинок: product_id → (bytes|None, ts).
        # Telegram не переваривает прямые URL МС (нестандартный порт :8080),
        # поэтому качаем сами и отправляем как BufferedInputFile.
        self._cache_image_bytes: dict[str, tuple[bytes | None, float]] = {}

    # -------------------- HTTP --------------------

    async def _http_get_images(self, url: str) -> dict:
        """GET для /images-эндпоинтов МС через общий пул и семафор (лимит 8)."""
        async with self._image_meta_semaphore:
            try:
                r = await self._img_client_auth.get(url)
                r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as e:
                logger.error(
                    "[МойСклад] HTTP %s на %s: %s",
                    e.response.status_code, url, e.response.text[:300],
                )
                return {"_error": str(e.response.status_code)}
            except Exception as e:  # noqa: BLE001
                logger.error("[МойСклад] %s на %s", e, url)
                return {"_error": str(e)}

    async def _http_get(self, url: str) -> dict:
        """
        GET без URL-кодирования query string (критично для filter=productFolder=<href>).
        URL формируем вручную.
        """
        async with self._semaphore:
            try:
                async with httpx.AsyncClient(
                    timeout=API_TIMEOUT, headers=self._headers
                ) as client:
                    r = await client.get(url)
                    r.raise_for_status()
                    return r.json()
            except httpx.HTTPStatusError as e:
                logger.error(
                    "[МойСклад] HTTP %s на %s: %s",
                    e.response.status_code, url, e.response.text[:300],
                )
                return {"_error": str(e.response.status_code)}
            except Exception as e:  # noqa: BLE001
                logger.error("[МойСклад] %s на %s", e, url)
                return {"_error": str(e)}

    async def _http_get_follow(self, url: str) -> httpx.Response | None:
        """
        GET с авторизацией и follow_redirects=False — для endpoint-ов,
        которые возвращают 302 на pre-signed cloud URL (download image).
        """
        async with self._semaphore:
            try:
                async with httpx.AsyncClient(
                    timeout=API_TIMEOUT, headers=self._headers
                ) as client:
                    return await client.get(url, follow_redirects=False)
            except Exception as e:  # noqa: BLE001
                logger.error("[МойСклад] download err %s on %s", e, url)
                return None

    async def _paginate_assortment(
        self, folder_id: str, *, expand_images: bool = False
    ) -> list[dict]:
        """
        Тянет ВСЁ содержимое папки через
          /entity/assortment?filter=productFolder=<href>&limit=100&offset=N
        Возвращает сырые rows (product/variant/service).

        expand_images=True добавляет &expand=images — тогда URL картинок
        приходят прямо в ответе, без дополнительных запросов /images.
        """
        folder_href = f"{BASE_URL}/entity/productfolder/{folder_id}"
        collected: list[dict] = []
        offset = 0
        page = 1000  # МС поддерживает до 1000; один запрос = вся папка без постраничных зависаний
        expand = "&expand=images" if expand_images else ""
        while True:
            url = (
                f"{BASE_URL}/entity/assortment"
                f"?filter=productFolder={folder_href}"
                f"&limit={page}&offset={offset}{expand}"
            )
            resp = await self._http_get(url)
            if resp.get("_error"):
                logger.error("[МойСклад] пагинация папки %s прервана: %s",
                             folder_id, resp.get("_error"))
                break
            rows = resp.get("rows") or []
            collected.extend(rows)
            offset += len(rows)
            if len(rows) < page:
                break
        logger.info("[МойСклад] Папка %s: получено %d записей", folder_id, len(collected))
        return collected

    # -------------------- Нормализация одного товара/услуги --------------------

    @staticmethod
    def _extract_sale_price(item: dict) -> float:
        """
        «Цена продажи» → рубли. МС стабильно отдаёт цены в копейках
        (salePrices[i].value=68000 → 680 ₽), делим на 100.
        """
        sale_prices = item.get("salePrices") or []
        for sp in sale_prices:
            pt = sp.get("priceType") or {}
            if pt.get("externalCode") == PRICE_TYPE_SALE_EXT:
                return float(sp.get("value", 0)) / 100
        # fallback: первая цена
        if sale_prices:
            return float(sale_prices[0].get("value", 0)) / 100
        return PRICE_UNKNOWN

    async def dump_wrap_services_for_operator(self) -> str:
        """
        Для /refresh_catalog: сырой расклад цен всех услуг упаковки
        с датами обновления в МС. Чтобы оператор сразу видел, какая
        цена реально приходит от API, без догадок.
        """
        self._cache_wrap_services = None
        self._cache_products.pop(f"{FOLDER_WRAP_DIZ}:noexp", None)
        self._cache_products.pop(f"{FOLDER_WRAP_ALT}:noexp", None)
        services = await self.get_wrap_services()

        lines = ["📊 <b>Услуги упаковки (данные из МС):</b>"]
        services.sort(key=lambda s: (s["wrap_type"], s["size"]))
        for s in services:
            updated = s.get("path_name")  # reserved; API updated лучше взять прямо
            lines.append(
                f"• {s['name']}: <b>{int(s['price'])} ₽</b>  [код {s['code']}]"
            )
        return "\n".join(lines)

    @staticmethod
    def _extract_attributes(item: dict) -> list[dict]:
        """Возвращает нормализованный список атрибутов: [{name, type, value}]."""
        out = []
        for a in item.get("attributes") or []:
            out.append({
                "name": a.get("name"),
                "type": a.get("type"),
                "value": a.get("value"),
            })
        return out

    @staticmethod
    def _attr_has_true(item: dict, attr_name: str) -> bool:
        for a in item.get("attributes") or []:
            if a.get("name") == attr_name and a.get("type") == "boolean" and a.get("value") is True:
                return True
        return False

    def _normalize_item(self, raw: dict, kind: str | None = None) -> dict:
        """
        Приводит product/variant/service из assortment к единой dict-структуре:
          id, type, article, code, uid, name, display_name, price,
          has_image, image_href (meta для fetch), variants_count,
          attributes (список), dimensions (dict|None), path_name
        kind: "box" / "paper" / "ribbon" / "wrap" — используется для формирования
        display_name через clean_product_name. name остаётся оригинальным.
        """
        meta = raw.get("meta") or {}
        item_type = meta.get("type") or "product"  # product|variant|service
        images_block = raw.get("images") or {}
        images_meta = images_block.get("meta") or {}
        images_href = images_meta.get("href")
        images_count = images_meta.get("size", 0) or 0
        # Если запрос был с expand=images — rows уже в ответе, без доп. запроса.
        images_rows = images_block.get("rows") or []

        name = raw.get("name") or ""
        dims = parse_dims_from_name(name)

        # Фолбэк для коробок без LxWxH в имени: атрибуты "Длина/Ширина/Высота"
        if dims is None and item_type in ("product", "variant"):
            attrs = raw.get("attributes") or []
            a_map = {a.get("name"): a.get("value") for a in attrs}
            if a_map.get("Длина") and a_map.get("Ширина") and a_map.get("Высота"):
                try:
                    l = int(float(a_map["Длина"]))
                    w = int(float(a_map["Ширина"]))
                    h = int(float(a_map["Высота"]))
                    if l > 0 and w > 0 and h > 0:
                        dims = {"kind": "lwh", "length": l, "width": w, "height": h}
                except (TypeError, ValueError):
                    pass

        article = raw.get("article")
        code = raw.get("code")

        display_name = clean_product_name(name, kind) if kind else name

        # Для variant: href родительского product — нужен для fallback картинки,
        # т.к. у variant-а своя часто пустая, а у product-родителя — есть.
        parent_product_href = None
        if item_type == "variant":
            parent_meta = (raw.get("product") or {}).get("meta") or {}
            parent_product_href = parent_meta.get("href")

        return {
            "id": raw.get("id"),
            "type": item_type,
            "article": article,
            "code": code,
            "uid": build_unique_key(code, article),
            "name": name,
            "display_name": display_name or name,
            "kind": kind,
            "path_name": raw.get("pathName") or "",
            "parent_product_href": parent_product_href,
            "price": self._extract_sale_price(raw),
            "images_href": images_href,
            "images_rows": images_rows,
            "has_image": images_count > 0,
            "variants_count": raw.get("variantsCount", 0) or 0,
            "attributes": self._extract_attributes(raw),
            "dimensions": dims,
            # Маппинг gender/occasion → bool
            "attr_male": self._attr_has_true(raw, "Мужчине"),
            "attr_female": self._attr_has_true(raw, "Девушке"),
            "attr_child": self._attr_has_true(raw, "Ребенку"),
        }

    # -------------------- Папки: получение и кеш --------------------

    async def get_products_in_folder(
        self, folder_id: str, *, expand_images: bool = False
    ) -> list[dict]:
        """
        Нормализованный список всех записей (product|variant|service) в папке.
        Кеш 5 минут. expand_images=True запрашивает URL картинок inline.
        """
        cache_key = f"{folder_id}:{'exp' if expand_images else 'noexp'}"
        cached = self._cache_products.get(cache_key)
        if cached and time.time() - cached[1] < CACHE_TTL:
            return cached[0]
        raw_rows = await self._paginate_assortment(folder_id, expand_images=expand_images)
        kind = FOLDER_KIND.get(folder_id)
        items = [self._normalize_item(r, kind=kind) for r in raw_rows]
        self._cache_products[cache_key] = (items, time.time())
        return items

    async def list_subfolders(self, parent_folder_id: str) -> list[str]:
        """
        Возвращает UUID всех непосредственных подпапок.

        На /entity/productfolder фильтр по productFolder не работает (412),
        поэтому тянем все папки одним запросом и отфильтровываем локально
        по meta.href родителя.
        """
        resp = await self._http_get(f"{BASE_URL}/entity/productfolder?limit=1000")
        all_folders = resp.get("rows") or []
        parent_href = f"{BASE_URL}/entity/productfolder/{parent_folder_id}"
        return [
            f["id"] for f in all_folders
            if (f.get("productFolder") or {}).get("meta", {}).get("href") == parent_href
        ]

    async def get_products_in_folder_tree(
        self, root_folder_id: str, *, inherit_kind: bool = True,
        expand_images: bool = False,
    ) -> list[dict]:
        """
        Получает товары из папки и всех её непосредственных подпапок.

        Идём на один уровень вглубь (для лент этого достаточно: Атлас/Репс —
        листовые подпапки). Если позже появятся более глубокие — легко
        расширить до BFS.

        inherit_kind: kind подпапок возьмём от root_folder_id. Для папок без
        явного kind в FOLDER_KIND подпапки без kind (display_name = name).
        """
        items = await self.get_products_in_folder(root_folder_id, expand_images=expand_images)
        sub_ids = await self.list_subfolders(root_folder_id)
        if not sub_ids:
            return items

        parent_kind = FOLDER_KIND.get(root_folder_id)

        async def _sub(fid: str) -> list[dict]:
            if inherit_kind and parent_kind and fid not in FOLDER_KIND:
                FOLDER_KIND[fid] = parent_kind
            return await self.get_products_in_folder(fid, expand_images=expand_images)

        sub_items_lists = await asyncio.gather(*(_sub(f) for f in sub_ids))
        for sub_items in sub_items_lists:
            items.extend(sub_items)
        logger.info(
            "[МойСклад] Tree %s: корень + %d подпапок → всего %d товаров",
            root_folder_id, len(sub_ids), len(items),
        )
        return items

    async def get_wrap_services(self) -> list[dict]:
        """
        Услуги упаковки (flat/cube). Три уровня поиска:
        1. Папка FOLDER_WRAP_DIZ («Диз Упаковка»)
        2. Папка FOLDER_WRAP_ALT («Упаковка») — fallback если первая пустая
        3. Все услуги через /entity/service — последний fallback

        Цена берётся из salePrices «Цена продажи».
        Кеш — 60 сек.
        """
        if (
            self._cache_wrap_services
            and time.time() - self._cache_wrap_services[1] < SERVICES_CACHE_TTL
        ):
            return self._cache_wrap_services[0]

        # Сбрасываем кеш продуктов для обеих папок (правильные ключи с суффиксом)
        self._cache_products.pop(f"{FOLDER_WRAP_DIZ}:noexp", None)
        self._cache_products.pop(f"{FOLDER_WRAP_ALT}:noexp", None)

        items: list[dict] = []

        # Уровень 1: основная папка
        items = await self.get_products_in_folder(FOLDER_WRAP_DIZ)
        if not items:
            logger.warning("[wrap] FOLDER_WRAP_DIZ пуста — пробую FOLDER_WRAP_ALT")
            items = await self.get_products_in_folder(FOLDER_WRAP_ALT)

        # Уровень 2: если обе папки пустые — все услуги МС
        if not items:
            logger.warning("[wrap] Обе папки пусты — ищу через /entity/service")
            raw = await self._http_get(f"{BASE_URL}/entity/service?limit=200")
            raw_rows = raw.get("rows") or []
            items = [self._normalize_item(r, "wrap") for r in raw_rows]

        wrap = []
        for it in items:
            if it["type"] not in ("service", "product"):
                continue
            dims = it["dimensions"]
            if not dims or dims["kind"] not in ("flat", "cube"):
                continue
            wrap.append({
                **it,
                "wrap_type": dims["kind"],
                "size": dims["length"],
            })
            logger.info(
                "[wrap-service] %s | type=%s size=%d | price=%.2f ₽ | code=%s",
                it["name"], dims["kind"], dims["length"], it["price"], it["code"],
            )
        self._cache_wrap_services = (wrap, time.time())
        logger.info("[МойСклад] Услуг упаковки в кеше: %d (TTL=%ds)", len(wrap), SERVICES_CACHE_TTL)
        return wrap

    def clear_cache(self) -> None:
        """Принудительный сброс всех кешей (товары, услуги, остатки, картинки)."""
        self._cache_products.clear()
        self._cache_wrap_services = None
        self._cache_stock.clear()
        self._cache_image.clear()
        self._cache_image_bytes.clear()
        logger.info("[МойСклад] Все кеши сброшены")

    # -------------------- Картинки --------------------

    async def get_product_image_url(self, product: dict) -> str | None:
        """
        Публичный URL картинки для Telegram.

        Стратегия:
        1) Берём metadata картинки через /entity/product/{id}/images.
        2) downloadHref → GET с Bearer-токеном, follow_redirects=False →
           302 на pre-signed cloud URL (работает без авторизации ~1 день,
           отдаёт полноразмерный JPG/PNG). Это предпочтительный вариант —
           Telegram отлично его жуёт.
        3) Fallback: tiny.href (png 1-2 КБ, маленькое превью).

        Логируем каждый шаг, чтобы в случае «не приходят картинки» видно было,
        где именно оборвалось.
        """
        pid = product.get("id")
        name_short = (product.get("name") or "")[:40]
        if not pid or not product.get("has_image") or not product.get("images_href"):
            logger.debug(
                "[image] skip %s (%s): has_image=%s images_href=%s",
                pid, name_short, product.get("has_image"), product.get("images_href"),
            )
            return None

        cached = self._cache_image.get(pid)
        if cached and time.time() - cached[1] < CACHE_TTL:
            return cached[0]

        meta_resp = await self._http_get(product["images_href"])
        rows = meta_resp.get("rows") or []
        if not rows:
            logger.warning("[image] %s (%s): /images вернул 0 rows", pid, name_short)
            self._cache_image[pid] = (None, time.time())
            return None

        first = rows[0]
        download_href = (first.get("meta") or {}).get("downloadHref")
        tiny_href = (first.get("tiny") or {}).get("href")

        url: str | None = None
        if download_href:
            r = await self._http_get_follow(download_href)
            if r is not None and r.status_code in (301, 302, 303, 307, 308):
                url = r.headers.get("location")
                logger.info(
                    "[image] %s (%s): cloud URL via downloadHref status=%s ctype=%s",
                    pid, name_short, r.status_code,
                    r.headers.get("content-type"),
                )
            else:
                logger.warning(
                    "[image] %s (%s): downloadHref не дал редирект (status=%s), fallback на tiny",
                    pid, name_short,
                    None if r is None else r.status_code,
                )

        if not url:
            url = tiny_href
            if url:
                logger.info("[image] %s (%s): использую tiny.href", pid, name_short)
            else:
                logger.warning("[image] %s (%s): нет ни downloadHref, ни tiny", pid, name_short)

        self._cache_image[pid] = (url, time.time())
        return url

    async def attach_image_urls(self, products: list[dict]) -> None:
        """Параллельно подгружает URL картинок, мутирует products (ключ 'image_url')."""
        async def _one(p: dict) -> None:
            p["image_url"] = await self.get_product_image_url(p)

        await asyncio.gather(*(_one(p) for p in products))

    async def fetch_image_bytes(self, product: dict) -> bytes | None:
        """
        Скачивает байты картинки товара для Telegram.

        Telegram не умеет сам скачать cloud-URL МС (нестандартный порт :8080
        → "WEBPAGE_MEDIA_EMPTY"), поэтому качаем у себя и отправляем как
        BufferedInputFile.

        Стратегия:
        1) downloadHref с Bearer — полноразмерный JPG/PNG (~18 КБ–2 МБ).
           Shared connection pool убирает TLS-overhead, поэтому за 40 с
           успеваем скачать 10 картинок параллельно.
        2) miniature.href с Bearer (~13–50 КБ, ~240–300px) — если downloadHref
           недоступен.
        3) tiny.href (публичный CDN, ~2 КБ, 80×80px) — последний fallback.

        На каждом шаге детально логируется результат через [img-fetch],
        чтобы можно было быстро диагностировать потерю картинок в галерее.
        """
        pid = product.get("id")
        name = (product.get("name") or "")[:60]

        if not pid:
            logger.warning("[img-fetch] skip: no id")
            return None

        cached = self._cache_image_bytes.get(pid)
        if cached and time.time() - cached[1] < CACHE_TTL:
            cached_bytes = cached[0]
            logger.info(
                "[img-fetch] CACHED %s | bytes=%s",
                name, len(cached_bytes) if cached_bytes else None,
            )
            return cached_bytes

        # Если expand=images был в запросе — rows уже есть в продукте,
        # не нужен дополнительный API-запрос.
        rows = list(product.get("images_rows") or [])

        if not rows:
            # Fallback: запрашиваем /images отдельно.
            if product.get("images_href"):
                meta_resp = await self._http_get_images(product["images_href"])
                rows = meta_resp.get("rows") or []

            # Fallback для variant: если у variant нет картинок — берём у родителя.
            # Выполняем всегда когда rows пусты, независимо от наличия images_href.
            if not rows and product.get("parent_product_href"):
                parent_images_href = product["parent_product_href"] + "/images"
                parent_resp = await self._http_get_images(parent_images_href)
                parent_rows = parent_resp.get("rows") or []
                if parent_rows:
                    logger.info(
                        "[img-fetch] FALLBACK-PARENT %s | variant без картинок, беру у parent",
                        name,
                    )
                    rows = parent_rows

        if not rows:
            logger.warning("[img-fetch] NO ROWS %s | /images пусто", name)
            self._cache_image_bytes[pid] = (None, time.time())
            return None

        first = rows[0]
        download_href = (first.get("meta") or {}).get("downloadHref")
        miniature_href = (first.get("miniature") or {}).get("href")
        tiny_href = (first.get("tiny") or {}).get("href")

        content: bytes | None = None

        async def _try(url: str, with_auth: bool, label: str) -> bytes | None:
            """Скачивает байты по URL через общий пул. Логирует результат."""
            if not url:
                return None
            client = self._img_client_auth if with_auth else self._img_client_noauth
            async with self._image_semaphore:
                try:
                    r = await client.get(url)
                    ct = r.headers.get("content-type", "")
                    size = len(r.content)
                    # Принимаем 200 с достаточным содержимым —
                    # МС-CDN иногда отдаёт application/octet-stream.
                    if r.status_code == 200 and size > 100 and "text/html" not in ct:
                        logger.info(
                            "[img-fetch] OK %s via %s | status=%s ctype=%s bytes=%d",
                            name, label, r.status_code, ct, size,
                        )
                        return r.content
                    logger.warning(
                        "[img-fetch] FAIL %s via %s | status=%s ctype=%s bytes=%d body=%s",
                        name, label, r.status_code, ct, size, r.text[:150],
                    )
                    return None
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        "[img-fetch] EXC %s via %s | %s: %s",
                        name, label, type(e).__name__, e,
                    )
                    return None

        # 1) Полноразмерный JPG/PNG через downloadHref.
        #    _img_client_auth: follow_redirects=True — один запрос, CDN
        #    принимает Bearer-заголовок и отдаёт полный файл.
        content = await _try(download_href, with_auth=True, label="downloadHref")
        # 2) Миниатюра (~13–50 КБ) — если downloadHref недоступен.
        if content is None:
            content = await _try(miniature_href, with_auth=True, label="miniature")
        # 3) Tiny — публичный CDN, ~80×80px, самый последний fallback.
        if content is None:
            content = await _try(tiny_href, with_auth=False, label="tiny")

        if content is None:
            logger.error(
                "[img-fetch] ALL-FAIL %s | dl=%s mini=%s tiny=%s",
                name, bool(download_href), bool(miniature_href), bool(tiny_href),
            )

        self._cache_image_bytes[pid] = (content, time.time())
        return content

    async def attach_image_bytes(self, products: list[dict]) -> None:
        """
        Подгружает байты картинок в ключ 'image_bytes'. Для Telegram это
        единственный рабочий способ — прямые URL МС он не жуёт.
        """
        async def _one(p: dict) -> None:
            p["image_bytes"] = await self.fetch_image_bytes(p)

        await asyncio.gather(*(_one(p) for p in products))

    # -------------------- Остатки --------------------

    async def get_stock_by_warehouse(self, product_id: str) -> dict:
        """
        Возвращает {"Таганка": int, "Плющиха": int, "total": int, "raw": {...}}.
        Значения — сумма остатков конкретного варианта/товара на каждом складе.
        При ошибке возвращает total=STOCK_UNKNOWN и warehouses={}.
        """
        url = (
            f"{BASE_URL}/report/stock/bystore"
            f"?filter=product={BASE_URL}/entity/product/{product_id}"
        )
        resp = await self._http_get(url)
        if resp.get("_error"):
            return {"Таганка": 0, "Плющиха": 0, "total": STOCK_UNKNOWN, "raw": {}}

        rows = resp.get("rows") or []
        t_stock = 0
        p_stock = 0
        total = 0
        raw_map: dict[str, float] = {}
        for row in rows:
            for s in row.get("stockByStore") or []:
                wh_name = s.get("name") or ""
                stock = int(s.get("stock") or 0)
                raw_map[wh_name] = raw_map.get(wh_name, 0) + stock
                display = WAREHOUSE_DISPLAY.get(wh_name)
                if display == "Таганка":
                    t_stock += stock
                elif display == "Плющиха":
                    p_stock += stock
                total += stock
        return {
            "Таганка": t_stock,
            "Плющиха": p_stock,
            "total": total,
            "raw": raw_map,
        }

    async def get_stock_for_variant(self, variant_id: str) -> dict:
        """
        Вариант (модификация) запрашивается отдельным фильтром по variant href.
        """
        url = (
            f"{BASE_URL}/report/stock/bystore"
            f"?filter=variant={BASE_URL}/entity/variant/{variant_id}"
        )
        resp = await self._http_get(url)
        if resp.get("_error"):
            return {"Таганка": 0, "Плющиха": 0, "total": STOCK_UNKNOWN, "raw": {}}

        rows = resp.get("rows") or []
        t_stock = 0
        p_stock = 0
        total = 0
        raw_map: dict[str, float] = {}
        for row in rows:
            for s in row.get("stockByStore") or []:
                wh_name = s.get("name") or ""
                stock = int(s.get("stock") or 0)
                raw_map[wh_name] = raw_map.get(wh_name, 0) + stock
                display = WAREHOUSE_DISPLAY.get(wh_name)
                if display == "Таганка":
                    t_stock += stock
                elif display == "Плющиха":
                    p_stock += stock
                total += stock
        return {
            "Таганка": t_stock,
            "Плющиха": p_stock,
            "total": total,
            "raw": raw_map,
        }

    async def get_stock_for_item(self, item: dict) -> dict:
        """Универсальный геттер: product или variant — выбирает нужный endpoint."""
        if item.get("type") == "variant":
            return await self.get_stock_for_variant(item["id"])
        return await self.get_stock_by_warehouse(item["id"])

    async def get_stocks_for_folder(self, folder_id: str) -> dict[str, dict]:
        """
        Одним запросом подтягивает остатки по складам для всех товаров/вариантов
        папки через /report/stock/bystore?filter=productFolder=<href>&limit=1000.
        Возвращает {item_id: {"Таганка": int, "Плющиха": int, "total": int, "raw": {...}}}.
        item_id извлекается из meta.href каждой строки.
        Результат кешируется на STOCK_CACHE_TTL секунд.
        """
        cached = self._cache_stock.get(folder_id)
        if cached and time.time() - cached[1] < STOCK_CACHE_TTL:
            logger.info(
                "[МойСклад] Остатки папки %s: из кеша (%d товаров)",
                folder_id, len(cached[0]),
            )
            return cached[0]

        folder_href = f"{BASE_URL}/entity/productfolder/{folder_id}"
        collected: dict[str, dict] = {}
        fetch_error = False
        offset = 0
        page = 1000
        while True:
            url = (
                f"{BASE_URL}/report/stock/bystore"
                f"?filter=productFolder={folder_href}"
                f"&limit={page}&offset={offset}"
            )
            resp = await self._http_get(url)
            if resp.get("_error"):
                logger.error("[МойСклад] Остатки папки %s: %s", folder_id, resp["_error"])
                fetch_error = True
                break
            rows = resp.get("rows") or []
            for row in rows:
                href = (row.get("meta") or {}).get("href", "")
                # href вида .../entity/product/<id> или .../entity/variant/<id>?expand=...
                item_id = href.split("/")[-1].split("?")[0]
                t_stock = 0
                p_stock = 0
                total = 0
                raw_map: dict[str, int] = {}
                for s in row.get("stockByStore") or []:
                    wh_name = s.get("name") or ""
                    stock = int(s.get("stock") or 0)
                    raw_map[wh_name] = raw_map.get(wh_name, 0) + stock
                    display = WAREHOUSE_DISPLAY.get(wh_name)
                    if display == "Таганка":
                        t_stock += stock
                    elif display == "Плющиха":
                        p_stock += stock
                    total += stock
                collected[item_id] = {
                    "Таганка": t_stock,
                    "Плющиха": p_stock,
                    "total": total,
                    "raw": raw_map,
                }
            offset += len(rows)
            if len(rows) < page:
                break
        logger.info(
            "[МойСклад] Остатки папки %s: %d товаров (одним запросом)",
            folder_id, len(collected),
        )
        # Не кешируем пустой результат после сетевой ошибки — иначе следующий
        # запрос получит из кеша "0 остатков" и все коробки окажутся недоступны.
        if not fetch_error:
            self._cache_stock[folder_id] = (collected, time.time())
        elif cached:
            # При сетевой ошибке возвращаем устаревший кеш, если он есть
            logger.warning(
                "[МойСклад] Остатки папки %s: сетевая ошибка, использую устаревший кеш (%d товаров)",
                folder_id, len(cached[0]),
            )
            return cached[0]
        return collected

    async def attach_stocks(self, items: list[dict], folder_id: str | None = None) -> None:
        """
        Подгружает остатки. Если указан folder_id — делает 1 пакетный запрос на
        всю папку и распределяет по items (эффективно, когда items много).
        Иначе — N параллельных запросов по одному на item.
        """
        if folder_id:
            bulk = await self.get_stocks_for_folder(folder_id)
            # Если bulk пустой — API вернул ошибку; ставим STOCK_UNKNOWN,
            # чтобы _narrow_to_min_available_size не отфильтровала все коробки.
            stock_unavailable = len(bulk) == 0
            for it in items:
                found = bulk.get(it["id"])
                if found is not None:
                    it["stock"] = found
                elif stock_unavailable:
                    it["stock"] = {"Таганка": 0, "Плющиха": 0, "total": STOCK_UNKNOWN, "raw": {}}
                else:
                    it["stock"] = {"Таганка": 0, "Плющиха": 0, "total": 0, "raw": {}}
            return

        async def _one(it: dict) -> None:
            it["stock"] = await self.get_stock_for_item(it)

        await asyncio.gather(*(_one(it) for it in items))

    # -------------------- Подбор услуги упаковки --------------------

    async def find_wrap_service(
        self, wrap_type: str, required_size: int
    ) -> dict | None:
        """
        Возвращает услугу ближайшего размера >= required_size для типа flat/cube.
        None — если подходящего размера в МС нет.
        """
        services = await self.get_wrap_services()
        candidates = [s for s in services if s["wrap_type"] == wrap_type]
        candidates.sort(key=lambda s: s["size"])
        for s in candidates:
            if s["size"] >= required_size:
                return s
        return None

    # -------------------- Подбор коробок --------------------

    async def find_suitable_boxes(
        self,
        gift_l: float,
        gift_w: float,
        gift_h: float,
        quantity: int,
        gender: str | None = None,
        occasion: str | None = None,
        include_no_dims: bool = False,
    ) -> list[dict]:
        """
        Возвращает коробки, подходящие для подарка.

        Логика:
        1. Берём все продукты и варианты из папки Подарочные коробки.
        2. Если у продукта variants_count > 0 — подменяем его вариантами (через
           /entity/variant?filter=productid=<id>), т.к. каждый вариант имеет свои
           остатки/картинку и нужен для подбора.
        3. Физический фильтр по габаритам (box_fits): с учётом поворота.
        4. include_no_dims — если True, добавляем в конец коробки без размеров
           (их показываем как «нестандартные»).
        5. Остатки проверяем отдельно (attach_stocks).
        6. Фильтр по gender/occasion — по булевым атрибутам (если заданы).

        Возвращает список normalized-items, отсортированных по длине+ширина
        (меньшие подходящие — первыми).
        """
        from bot.utils.pricing import box_fits

        # Без expand_images: ответ в разы меньше → обе страницы грузятся без
        # тайм-аута. Картинки для выбранных коробок подгружаем отдельно через
        # fetch_image_bytes (он сам делает fallback: images_rows → /images →
        # parent_product_href + /images).
        raw_items = await self.get_products_in_folder(FOLDER_BOXES, expand_images=False)

        # Шаг А: разворачиваем продукты с variantsCount > 0 в их варианты.
        # В assortment варианты уже есть (отдельные строки type=variant).
        # Но некоторые продукты-родители тоже приходят — их надо исключить, если
        # по ним заведены варианты, иначе будут дубли «главный + варианты».
        parents_with_variants: set[str] = {
            it["id"] for it in raw_items
            if it["type"] == "product" and it["variants_count"] > 0
        }

        items = [
            it for it in raw_items
            if not (it["type"] == "product" and it["id"] in parents_with_variants)
        ]

        # Шаг А.1: выбрасываем коробки без полных размеров (длина/ширина/высота).
        # Без размеров нельзя проверить физическое вхождение подарка, а в каталоге
        # такие товары обычно и без картинки — для галереи бесполезны.
        total_before_size_filter = len(items)
        items = [
            it for it in items
            if _has_full_dimensions(it)
        ]
        dropped = total_before_size_filter - len(items)
        if dropped:
            logger.info(
                "[boxes] Отфильтровано без размеров: %d из %d (осталось %d)",
                dropped, total_before_size_filter, len(items),
            )

        # Шаг Б: фильтр по атрибутам gender/occasion.
        if gender:
            target = GENDER_ATTR_NAMES.get(gender)
            if target == "Ребенку":
                items = [it for it in items if it["attr_child"]]
            elif target == "Девушке":
                items = [it for it in items if it["attr_female"]]
            elif target == "Мужчине":
                items = [it for it in items if it["attr_male"]]

        if occasion:
            target_attr = OCCASION_ATTR_NAMES.get(occasion, OCCASION_FALLBACK_ATTR)
            items = [it for it in items if self._any_boolean_true(it, target_attr)]

        # Шаг В: по габаритам.
        with_dims = [
            it for it in items
            if it["dimensions"] and it["dimensions"]["kind"] in ("lwh", "cube")
        ]
        fits = [
            it for it in with_dims
            if box_fits(
                (gift_l, gift_w, gift_h),
                (
                    it["dimensions"]["length"],
                    it["dimensions"]["width"],
                    it["dimensions"]["height"],
                ),
            )
        ]
        fits.sort(key=lambda it: (
            it["dimensions"]["length"] * it["dimensions"]["width"] * it["dimensions"]["height"]
        ))

        if include_no_dims:
            no_dims = [it for it in items if not it["dimensions"]]
            for it in no_dims:
                it["is_nonstandard"] = True
            fits.extend(no_dims)

        return fits

    @staticmethod
    def _any_boolean_true(item: dict, attr_name: str) -> bool:
        for a in item.get("attributes") or []:
            if a.get("name") == attr_name and a.get("type") == "boolean" and a.get("value") is True:
                return True
        return False

    # -------------------- Совместимость со старыми вызовами --------------------

    async def debug_raw_responses(self, article: str | None = None) -> dict[str, dict]:
        """
        /debug_stock в чате оператора: сырые ответы ключевых эндпоинтов.
        """
        result: dict[str, dict] = {}

        async def _get(url: str) -> dict:
            return await self._http_get(url)

        product_resp = await _get(f"{BASE_URL}/entity/product?limit=1")
        rows = product_resp.get("rows") or []
        result["product"] = rows[0] if rows else product_resp

        url_all = f"{BASE_URL}/report/stock/all?limit=1"
        if article:
            url_all += f"&filter=article={article}"
        stock_all = await _get(url_all)
        rows = stock_all.get("rows") or []
        result["stock_all"] = rows[0] if rows else stock_all

        url_by = f"{BASE_URL}/report/stock/bystore?limit=1"
        if article:
            url_by += f"&filter=article={article}"
        stock_bystore = await _get(url_by)
        rows = stock_bystore.get("rows") or []
        result["stock_bystore"] = rows[0] if rows else stock_bystore

        return result


# Глобальный клиент
moysklad_client = MoyskladClient()
