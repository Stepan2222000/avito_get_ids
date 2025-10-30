"""Асинхронный запуск парсера продавцов с использованием Playwright."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from itertools import cycle
from pathlib import Path
from typing import Any, Iterable, Tuple
from urllib.parse import urlparse

from playwright.async_api import Browser, Page, async_playwright

try:
    from .db_cache import DbConfig, ExistingItemsCache, load_existing_items_cache
except ImportError:  # pragma: no cover - запуск скрипта без пакета
    from db_cache import DbConfig, ExistingItemsCache, load_existing_items_cache

try:
    from avito_library import (
        CAPTCHA_DETECTOR_ID,
        PROXY_BLOCK_403_DETECTOR_ID,
        PROXY_BLOCK_429_DETECTOR_ID,
        SELLER_PROFILE_DETECTOR_ID,
        DetectionError,
        collect_seller_items,
        detect_page_state,
    )
except ImportError as exc:  # pragma: no cover - библиотека не установлена
    raise ImportError(
        "Не удалось импортировать пакет avito_library. "
        "Установите его командой `pip install git+https://github.com/Stepan2222000/avito-library.git@main`."
    ) from exc

BASE_DIR = Path(__file__).resolve().parent

SELLER_PARSER_LIMIT = 1000000
LOGGER = logging.getLogger("seller_parser")

SELLER_LIST_PATH = Path(os.getenv("SELLER_PARSER_LINKS_FILE") or (BASE_DIR / "links.txt"))
PROXY_LIST_PATH = Path(os.getenv("SELLER_PARSER_PROXIES_FILE") or (BASE_DIR / "proxies.txt"))
OUTPUT_DIR = Path(os.getenv("SELLER_PARSER_RESULTS_DIR") or (BASE_DIR / "results"))
LOG_PATH = Path(os.getenv("SELLER_PARSER_LOG_PATH") or (BASE_DIR / "seller_parser.log"))


SELLER_MIN_PRICE_ENV = os.getenv("SELLER_MIN_PRICE", "").strip()
if SELLER_MIN_PRICE_ENV.isdigit():
    SELLER_MIN_PRICE = int(SELLER_MIN_PRICE_ENV)
else:
    SELLER_MIN_PRICE = 8000

SELLER_ITEM_CONDITIONS_ENV = os.getenv("SELLER_ITEM_CONDITIONS", "")
if SELLER_ITEM_CONDITIONS_ENV.strip():
    SELLER_CONDITION_TITLES = tuple(
        value.strip() for value in SELLER_ITEM_CONDITIONS_ENV.split(",") if value.strip()
    )
else:
    SELLER_CONDITION_TITLES: tuple[str, ...] = ()
DEFAULT_CONCURRENCY = 15
MAX_ATTEMPTS_PER_SELLER = 3
MAX_TOTAL_ATTEMPTS = 6
WAIT_SELECTOR = 'div[data-marker="profile"]'
BLOCK_STATES = {PROXY_BLOCK_403_DETECTOR_ID}


def _env_flag(name: str, default: str = "0") -> bool:
    value = os.getenv(name, default)
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_display_pool() -> list[str]:
    raw = os.getenv("PLAYWRIGHT_DISPLAY_POOL", "")
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if values:
        return values
    default_display = os.getenv("DISPLAY")
    if default_display:
        return [default_display]
    return [":99"]


FILTER_ONLY_NEW_IDS = _env_flag("SELLER_PARSER_FILTER_ONLY_NEW", "1")

DB_SETTINGS = DbConfig(
    host=os.getenv("SELLER_PARSER_DB_HOST", "81.30.105.134"),
    port=int(os.getenv("SELLER_PARSER_DB_PORT", "5402")),
    database=os.getenv("SELLER_PARSER_DB_NAME", "avito_zamer"),
    user=os.getenv("SELLER_PARSER_DB_USER", "admin"),
    password=os.getenv("SELLER_PARSER_DB_PASSWORD", "Password123"),
)

EXISTING_ITEMS_CACHE: ExistingItemsCache | None = None


@dataclass(slots=True)
class ProxyConfig:
    server: str
    username: str | None = None
    password: str | None = None

    @property
    def playwright_dict(self) -> dict[str, str]:
        payload = {"server": self.server}
        if self.username:
            payload["username"] = self.username
        if self.password:
            payload["password"] = self.password
        return payload


def load_lines(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Файл {path} не найден")
    with path.open("r", encoding="utf-8") as file:
        return [line.strip() for line in file if line.strip() and not line.strip().startswith("#")]


def parse_proxies(lines: Iterable[str]) -> list[ProxyConfig]:
    proxies: list[ProxyConfig] = []
    for raw in lines:
        parts = raw.split(":")
        if len(parts) == 4:
            first, second, third, fourth = parts
            if second.isdigit():  # host:port:user:pass
                host, port, username, password = first, second, third, fourth
            else:  # user:pass:host:port (старый формат)
                username, password, host, port = first, second, third, fourth
            server = f"http://{host}:{port}"
            proxies.append(ProxyConfig(server=server, username=username or None, password=password or None))
        elif len(parts) == 2:
            host, port = parts
            server = f"http://{host}:{port}"
            proxies.append(ProxyConfig(server=server))
        else:
            LOGGER.warning("Некорректная запись прокси: %s", raw)
    return proxies


def seller_slug(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if not path:
        slug = "seller"
    else:
        slug = path.split("/")[-1]
    slug = slug.split("?")[0]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", slug) or "seller"
    return slug


async def process_seller(
    page: Page,
    url: str,
    *,
    attempts: int = MAX_ATTEMPTS_PER_SELLER,
    min_price: int | None = None,
    condition_titles: Iterable[str] | None = None,
) -> dict[str, Any]:
    last_result: dict[str, Any] | None = None
    for attempt in range(1, attempts + 1):
        LOGGER.info("[page %s] Открываем %s (попытка %s/%s)", id(page), url, attempt, attempts)
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            LOGGER.warning("page.goto timeout для %s: %s", url, exc)
            await asyncio.sleep(2)
            continue
        # await asyncio.sleep(20)
        if response and response.status >= 400:
            LOGGER.warning("Получен статус %s по URL %s", response.status, url)

        if "#block" in (page.url or ""):
            LOGGER.warning("Выявлена блокировка по URL %s", url)
            result = {
                "state": PROXY_BLOCK_403_DETECTOR_ID,
                "seller_name": None,
                "item_ids": [],
                "pages_collected": 0,
                "is_complete": False,
            }
            last_result = result
            await asyncio.sleep(2)
            continue

        block_text = await page.locator("text=Доступ ограничен").count()
        if block_text:
            LOGGER.warning("Выявлена блокировка по содержимому для %s", url)
            result = {
                "state": PROXY_BLOCK_403_DETECTOR_ID,
                "seller_name": None,
                "item_ids": [],
                "pages_collected": 0,
                "is_complete": False,
            }
            last_result = result
            await asyncio.sleep(2)
            continue

        try:
            state = await detect_page_state(page, priority=[SELLER_PROFILE_DETECTOR_ID], last_response=response)
        except DetectionError:
            LOGGER.debug("Не удалось определить состояние страницы для %s", url)
            state = "detection_error"

        if state == SELLER_PROFILE_DETECTOR_ID:
            result = await collect_seller_items(
                page,
                min_price=min_price,
                condition_titles=condition_titles,
            )
        elif state in {CAPTCHA_DETECTOR_ID, PROXY_BLOCK_429_DETECTOR_ID}:
            LOGGER.info("Страница требует капчу/повтор: state=%s", state)
            result = await collect_seller_items(
                page,
                min_price=min_price,
                condition_titles=condition_titles,
            )
        elif state == PROXY_BLOCK_403_DETECTOR_ID:
            LOGGER.warning("Прокси заблокирован для %s", url)
            result = {
                "state": state,
                "seller_name": None,
                "item_ids": [],
                "pages_collected": 0,
                "is_complete": False,
            }
        elif state == "detection_error":
            result = {
                "state": state,
                "seller_name": None,
                "item_ids": [],
                "pages_collected": 0,
                "is_complete": False,
            }
        else:
            LOGGER.warning("Получено состояние %s для %s", state, url)
            result = {
                "state": state,
                "seller_name": None,
                "item_ids": [],
                "pages_collected": 0,
                "is_complete": False,
            }

        last_result = result
        if result.get("state") == SELLER_PROFILE_DETECTOR_ID:
            LOGGER.info("Успешно собрали продавца %s", url)
            return result

        LOGGER.warning(
            "Не удалось собрать продавца %s (state=%s). Повторяем...",
            url,
            result.get("state"),
        )
        await asyncio.sleep(3)
    return last_result or {
        "state": "unknown_error",
        "seller_name": None,
        "item_ids": [],
        "pages_collected": 0,
        "is_complete": False,
    }


async def worker(
    worker_id: int,
    queue: "asyncio.Queue[Tuple[str | None, int]]",
    semaphore: asyncio.Semaphore,
    proxy_cycle,
    proxy_lock: asyncio.Lock,
    playwright,
    display: str,
) -> None:
    await semaphore.acquire()
    browser: Browser | None = None
    context = None
    page: Page | None = None
    try:
        browser_env = _build_browser_env(display)
        LOGGER.info("Worker %s использует дисплей %s", worker_id, browser_env.get("DISPLAY"))
        browser = await playwright.chromium.launch(headless=False, env=browser_env)
        proxy = await _next_proxy(proxy_cycle, proxy_lock)
        LOGGER.info("Worker %s использует proxy=%s", worker_id, proxy.server if proxy else "no-proxy")
        context, page = await _open_context(browser, proxy)

        while True:
            url, attempt_index = await queue.get()
            if url is None:
                queue.task_done()
                LOGGER.info("Worker %s завершает работу", worker_id)
                break
            try:
                result = await process_seller(
                    page,
                    url,
                    min_price=SELLER_MIN_PRICE,
                    condition_titles=SELLER_CONDITION_TITLES or None,
                )
                if result.get("state") == SELLER_PROFILE_DETECTOR_ID:
                    await save_result(url, result)
                else:
                    if attempt_index + 1 < MAX_TOTAL_ATTEMPTS:
                        LOGGER.warning(
                            "Переносим %s на повторную попытку (%s/%s)",
                            url,
                            attempt_index + 1,
                            MAX_TOTAL_ATTEMPTS,
                        )
                        queue.put_nowait((url, attempt_index + 1))
                        if result.get("state") in BLOCK_STATES:
                            proxy = await _next_proxy(proxy_cycle, proxy_lock)
                        context, page = await _restart_context(browser, context, page, proxy)
                    else:
                        LOGGER.error(
                            "Достигнут предел попыток для %s, сохраняем результат со state=%s",
                            url,
                            result.get("state"),
                        )
                        await save_result(url, result)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Ошибка при обработке %s: %s", url, exc)
                proxy = await _next_proxy(proxy_cycle, proxy_lock)
                context, page = await _restart_context(browser, context, page, proxy)
            finally:
                queue.task_done()
    finally:
        if page:
            await page.close()
        if context:
            await context.close()
        if browser:
            await browser.close()
        semaphore.release()


async def save_result(url: str, result: dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    slug = seller_slug(url)
    output_path = OUTPUT_DIR / f"{slug}.json"
    is_complete = bool(result.get("is_complete", False))
    raw_item_ids = result.get("item_ids", []) or []
    normalized_ids: list[int] = []
    for item in raw_item_ids:
        if item is None:
            continue
        try:
            normalized_ids.append(int(item))
        except (TypeError, ValueError):
            LOGGER.warning("Пропущен некорректный item_id %r для %s", item, url)

    item_ids = normalized_ids
    if FILTER_ONLY_NEW_IDS:
        if EXISTING_ITEMS_CACHE is None:
            raise RuntimeError("Кэш существующих объявлений не загружен")
        fresh_ids = await EXISTING_ITEMS_CACHE.filter_new(item_ids)
        removed = len(item_ids) - len(fresh_ids)
        if removed:
            LOGGER.info("Для %s отфильтровано %s уже сохранённых объявлений", url, removed)
        item_ids = fresh_ids
        if not item_ids:
            LOGGER.info("Пропускаем сохранение %s: новые объявления не обнаружены", url)
            return

    payload = {
        "url": url,
        "state": result.get("state"),
        "seller_name": result.get("seller_name"),
        "pages_collected": result.get("pages_collected"),
        "items_total": len(item_ids),
        "item_ids": item_ids,
        "is_complete": is_complete,
        "has_more": not is_complete,
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    LOGGER.info("Сохранили %s (%s объявлений)", output_path, payload["items_total"])


async def main() -> None:
    logging.basicConfig(
        filename=LOG_PATH,
        filemode="a",
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    print("начали работу")

    global EXISTING_ITEMS_CACHE
    if FILTER_ONLY_NEW_IDS:
        LOGGER.info("Фильтрация объявлений по БД включена, загружаем кэш")
        print(">> Старт загрузки кэша объявлений из БД", flush=True)
        try:
            EXISTING_ITEMS_CACHE = await load_existing_items_cache(DB_SETTINGS)
        except Exception:
            LOGGER.exception("Не удалось загрузить кэш существующих объявлений")
            raise
        LOGGER.info(
            "Кэш подготовлен, уникальных объявлений в БД: %s",
            EXISTING_ITEMS_CACHE.size,
        )
        print(
            f">> Кэш загружен, найдено {EXISTING_ITEMS_CACHE.size} объявлений. Начинаем обработку продавцов.",
            flush=True,
        )

    seller_urls = load_lines(SELLER_LIST_PATH)
    if SELLER_PARSER_LIMIT > 0:
        seller_urls = seller_urls[:SELLER_PARSER_LIMIT]
    proxies = parse_proxies(load_lines(PROXY_LIST_PATH))

    concurrency_env = int(os.getenv("SELLER_PARSER_CONCURRENCY", "0") or 0)
    if concurrency_env > 0:
        concurrency = concurrency_env
    else:
        concurrency = min(len(proxies) or DEFAULT_CONCURRENCY, DEFAULT_CONCURRENCY)
        if concurrency == 0:
            concurrency = 1
    if proxies and concurrency > len(proxies):
        concurrency = len(proxies)

    display_pool = _resolve_display_pool()
    if concurrency > len(display_pool):
        LOGGER.warning(
            "Concurrency %s превышает доступные дисплеи (%s). Ограничиваем до %s.",
            concurrency,
            len(display_pool),
            len(display_pool),
        )
        concurrency = len(display_pool)
    if concurrency == 0:
        raise RuntimeError("Не удалось рассчитать число воркеров: нет доступных дисплеев")

    LOGGER.info(
        "Запускаем обработку %s продавцов, concurrency=%s, proxies=%s, displays=%s",
        len(seller_urls),
        concurrency,
        len(proxies),
        ", ".join(display_pool),
    )
    if SELLER_CONDITION_TITLES:
        LOGGER.info(
            "Фильтрация по состоянию: %s",
            ", ".join(SELLER_CONDITION_TITLES),
        )

    queue: asyncio.Queue[Tuple[str | None, int]] = asyncio.Queue()
    for url in seller_urls:
        queue.put_nowait((url, 0))

    semaphore = asyncio.Semaphore(concurrency)
    proxy_cycle = cycle(proxies) if proxies else None
    proxy_lock = asyncio.Lock()

    async with async_playwright() as playwright_instance:
        tasks = []
        for worker_id in range(concurrency):
            display = display_pool[worker_id]
            tasks.append(
                asyncio.create_task(
                    worker(
                        worker_id,
                        queue,
                        semaphore,
                        proxy_cycle,
                        proxy_lock,
                        playwright_instance,
                        display,
                    )
                )
            )

        await queue.join()

        for _ in range(concurrency):
            queue.put_nowait((None, 0))

        await asyncio.gather(*tasks)

    LOGGER.info("Работа завершена")


def _build_browser_env(display: str) -> dict[str, str]:
    env = dict(os.environ)
    if display:
        env["DISPLAY"] = display
    return env


async def _open_context(browser: Browser, proxy: ProxyConfig | None) -> tuple[Any, Page]:
    context_kwargs = {}
    if proxy:
        context_kwargs["proxy"] = proxy.playwright_dict
    context = await browser.new_context(**context_kwargs)

    async def _block_fonts(route, _request):
        await route.abort()

    await context.route("**/*.{woff,woff2}", _block_fonts)
    page = await context.new_page()
    return context, page


async def _restart_context(
    browser: Browser,
    context,
    page: Page,
    proxy: ProxyConfig | None,
) -> tuple[Any, Page]:
    try:
        if page:
            await page.close()
    except Exception:
        pass
    try:
        if context:
            await context.close()
    except Exception:
        pass
    return await _open_context(browser, proxy)


async def _next_proxy(proxy_cycle, proxy_lock: asyncio.Lock) -> ProxyConfig | None:
    if proxy_cycle is None:
        return None
    async with proxy_lock:
        return next(proxy_cycle)


if __name__ == "__main__":
    print("ыка4кеа")
    asyncio.run(asyncio.wait_for(main(), timeout=3600))
