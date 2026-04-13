"""Клиент API Мой склад для проверки остатков товаров."""

import asyncio
import logging
import time

import httpx

from bot.config import settings

logger = logging.getLogger(__name__)

# Таймаут запросов к API (секунды)
API_TIMEOUT = 10
# Значение при ошибке API (остаток неизвестен)
STOCK_UNKNOWN = -1
# Время жизни кеша остатков (секунды)
CACHE_TTL = 300  # 5 минут
# Максимум параллельных запросов к API (лимит Мой склад)
MAX_CONCURRENT_REQUESTS = 3

# ID типов цен в Мой склад
PRICE_TYPE_RETAIL = "cbcf493b-55bc-11d9-848a-00112f43529a"    # от 1 шт
PRICE_TYPE_FROM_30 = "4ddd989b-a4cf-4ea2-b4b6-ea24305c2188"   # от 30 шт
PRICE_TYPE_FROM_100 = "527cff8c-9784-4c2f-bff6-8c4f8a32ac8a"  # от 100 шт


class MoyskladClient:
    """Асинхронный клиент для работы с API Мой склад."""

    BASE_URL = "https://api.moysklad.ru/api/remap/1.2"

    def __init__(self) -> None:
        self._token = settings.MOYSKLAD_TOKEN
        self._headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }
        # Кеш остатков: article → (stock, timestamp)
        self._stock_cache: dict[str, tuple[int, float]] = {}
        # Кеш href товаров: article → href (не протухает — артикул→href не меняется)
        self._href_cache: dict[str, str] = {}
        # Кеш цен: article → {retail, from_30, from_100} (не протухает)
        self._price_cache: dict[str, dict[str, int]] = {}
        # Семафор для ограничения параллельных запросов
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    def _get_cached_stock(self, article: str) -> int | None:
        """Возвращает остаток из кеша, если он не протух. Иначе None."""
        if article in self._stock_cache:
            stock, ts = self._stock_cache[article]
            if time.time() - ts < CACHE_TTL:
                logger.info("[МойСклад] Кеш: артикул %s → %d шт", article, stock)
                return stock
            # Протух — удаляем
            del self._stock_cache[article]
        return None

    def _set_cached_stock(self, article: str, stock: int) -> None:
        """Сохраняет остаток в кеш."""
        self._stock_cache[article] = (stock, time.time())

    async def _find_product_href(self, article: str) -> str | None:
        """
        Находит href товара по артикулу через /entity/assortment.
        Кеширует href и цены навсегда (артикул→href не меняется).
        """
        if article in self._href_cache:
            return self._href_cache[article]

        url = f"{self.BASE_URL}/entity/assortment"
        params = {"filter": f"article={article}"}

        try:
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
                response = await client.get(url, headers=self._headers, params=params)
                response.raise_for_status()
                data = response.json()

            rows = data.get("rows", [])
            if not rows:
                logger.warning("[МойСклад] Товар с артикулом %s не найден в assortment", article)
                return None

            product = rows[0]
            href = product.get("meta", {}).get("href")
            logger.info("[МойСклад] Найден товар %s: %s", article, href)
            self._href_cache[article] = href

            # Извлекаем и кешируем цены из salePrices
            self._extract_prices(article, product)

            return href

        except (httpx.HTTPStatusError, httpx.RequestError, Exception) as e:
            logger.error("[МойСклад] Ошибка поиска товара по артикулу %s: %s", article, e)
            return None

    def _extract_prices(self, article: str, product: dict) -> None:
        """Извлекает цены из salePrices продукта и кеширует их."""
        prices = {"retail": 0, "from_30": 0, "from_100": 0}
        for sp in product.get("salePrices", []):
            pt = sp.get("priceType", {})
            ext_code = pt.get("externalCode", "")
            # value в копейках → делим на 100
            value = int(sp.get("value", 0)) // 100
            if ext_code == PRICE_TYPE_RETAIL:
                prices["retail"] = value
            elif ext_code == PRICE_TYPE_FROM_30:
                prices["from_30"] = value
            elif ext_code == PRICE_TYPE_FROM_100:
                prices["from_100"] = value

        self._price_cache[article] = prices
        logger.info("[МойСклад] Цены %s: розн=%d, от30=%d, от100=%d",
                    article, prices["retail"], prices["from_30"], prices["from_100"])

    async def check_stock(self, article: str) -> int:
        """
        Проверяет количество товара на складе по артикулу.

        Использует кеш (5 минут) и семафор (макс. 3 параллельных запроса).
        Двухшаговый запрос:
        1. GET /entity/assortment?filter=article={артикул} → href товара
        2. GET /report/stock/all?filter=product={href} → остаток

        Возвращает суммарное количество по всем складам.
        При ошибке → возвращает -1 (STOCK_UNKNOWN).
        """
        # Проверяем кеш
        cached = self._get_cached_stock(article)
        if cached is not None:
            return cached

        # Ограничиваем параллелизм через семафор
        async with self._semaphore:
            return await self._fetch_stock(article)

    async def _fetch_stock(self, article: str) -> int:
        """Выполняет запросы к API для получения остатка (внутренний метод)."""
        logger.info("[МойСклад] Проверка остатков для артикула %s", article)

        # Шаг 1: находим href товара по артикулу
        product_href = await self._find_product_href(article)
        if product_href is None:
            return STOCK_UNKNOWN

        # Шаг 2: запрашиваем остатки по href товара
        url = f"{self.BASE_URL}/report/stock/all"
        params = {"filter": f"product={product_href}"}

        try:
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
                response = await client.get(url, headers=self._headers, params=params)
                response.raise_for_status()
                data = response.json()

            rows = data.get("rows", [])
            if not rows:
                logger.info("[МойСклад] Товар %s: остатков нет", article)
                self._set_cached_stock(article, 0)
                return 0

            total_stock = sum(row.get("stock", 0) for row in rows)
            total_stock = int(total_stock)
            logger.info("[МойСклад] Остаток товара %s: %d шт", article, total_stock)
            self._set_cached_stock(article, total_stock)
            return total_stock

        except httpx.HTTPStatusError as e:
            logger.error(
                "[МойСклад] Ошибка HTTP: статус=%s, тело=%s",
                e.response.status_code, e.response.text[:500],
            )
            return STOCK_UNKNOWN

        except (httpx.RequestError, Exception) as e:
            logger.error("[МойСклад] Ошибка подключения: %s", e)
            return STOCK_UNKNOWN

    async def check_stock_multiple(self, articles: list[str]) -> dict[str, int]:
        """
        Параллельно проверяет остатки для списка артикулов.
        Возвращает dict: article → stock (или STOCK_UNKNOWN при ошибке).
        """
        tasks = [self.check_stock(article) for article in articles]
        results = await asyncio.gather(*tasks)
        return dict(zip(articles, results))

    async def check_stock_by_warehouse(self, article: str) -> dict:
        """
        Проверяет остатки товара с разбивкой по складам.

        Возвращает dict:
        {
            "total": int,
            "warehouses": {"Название склада": int, ...}
        }
        При ошибке total = STOCK_UNKNOWN, warehouses пуст.
        """
        async with self._semaphore:
            return await self._fetch_stock_by_warehouse(article)

    async def _fetch_stock_by_warehouse(self, article: str) -> dict:
        """
        Получает остатки с разбивкой по складам через /report/stock/bystore.

        Ответ API содержит rows[].stockByStore[] — массив складов с остатками.
        Каждый элемент stockByStore имеет: name (имя склада), stock (остаток).
        """
        logger.info("[МойСклад] Проверка остатков по складам для %s", article)

        product_href = await self._find_product_href(article)
        if product_href is None:
            return {"total": STOCK_UNKNOWN, "warehouses": {}}

        url = f"{self.BASE_URL}/report/stock/bystore"
        params = {"filter": f"product={product_href}"}

        try:
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
                response = await client.get(url, headers=self._headers, params=params)
                response.raise_for_status()
                data = response.json()

            rows = data.get("rows", [])
            if not rows:
                return {"total": 0, "warehouses": {}}

            # Логируем структуру первого ответа для отладки
            logger.info(
                "[МойСклад] bystore raw response для %s: rows=%d, first_row_keys=%s",
                article, len(rows), list(rows[0].keys()) if rows else [],
            )

            warehouses = {}
            total = 0
            for row in rows:
                stock_by_store = row.get("stockByStore", [])
                for store_entry in stock_by_store:
                    stock = int(store_entry.get("stock", 0))
                    wh_name = store_entry.get("name", "Неизвестный склад")
                    if stock > 0:
                        warehouses[wh_name] = warehouses.get(wh_name, 0) + stock
                        total += stock

            logger.info(
                "[МойСклад] Остатки %s по складам: %s (всего %d)",
                article, warehouses, total,
            )
            return {"total": total, "warehouses": warehouses}

        except Exception as e:
            logger.error("[МойСклад] Ошибка получения остатков по складам для %s: %s", article, e)
            return {"total": STOCK_UNKNOWN, "warehouses": {}}

    async def check_stock_by_warehouse_multiple(
        self, articles: list[str]
    ) -> dict[str, dict]:
        """
        Параллельно проверяет остатки по складам для списка артикулов.
        Возвращает dict: article → {"total": int, "warehouses": {...}}
        """
        tasks = [self.check_stock_by_warehouse(article) for article in articles]
        results = await asyncio.gather(*tasks)
        return dict(zip(articles, results))

    async def get_prices(self, article: str) -> dict[str, int]:
        """
        Возвращает все три цены для товара: {retail, from_30, from_100}.
        Если в кеше нет — делает запрос к API (через _find_product_href).
        """
        if article in self._price_cache:
            return self._price_cache[article]

        # Запрос к API подтянет и цены
        async with self._semaphore:
            await self._find_product_href(article)

        return self._price_cache.get(article, {"retail": 0, "from_30": 0, "from_100": 0})

    async def get_price_for_quantity(self, article: str, quantity: int) -> int:
        """
        Возвращает цену за штуку для товара с учётом количества.
        quantity < 30 → retail, 30-99 → from_30, ≥100 → from_100.
        """
        prices = await self.get_prices(article)
        if quantity >= 100:
            return prices["from_100"]
        elif quantity >= 30:
            return prices["from_30"]
        return prices["retail"]

    async def get_prices_multiple(self, articles: list[str]) -> dict[str, dict[str, int]]:
        """Параллельно получает цены для списка артикулов."""
        tasks = [self.get_prices(article) for article in articles]
        results = await asyncio.gather(*tasks)
        return dict(zip(articles, results))

    async def get_product_url(self, product_code: str) -> str | None:
        """Возвращает ссылку на товар (заглушка)."""
        return f"https://online.moysklad.ru/app/#good/edit?code={product_code}"


# Глобальный экземпляр клиента
moysklad_client = MoyskladClient()
