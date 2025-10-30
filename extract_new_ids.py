"""Извлечение новых ID из JSON, которых нет в БД."""

import asyncio
import json
import os
from pathlib import Path

try:
    from .db_cache import DbConfig, load_existing_items_cache
except ImportError:  # pragma: no cover - запуск как скрипта
    from db_cache import DbConfig, load_existing_items_cache


BASE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = Path(os.getenv("SELLER_PARSER_RESULTS_DIR") or (BASE_DIR / "results"))
OUTPUT_FILE = Path(os.getenv("SELLER_PARSER_NEW_IDS_PATH") or (BASE_DIR / "new_item_ids.txt"))

DB_SETTINGS = DbConfig(
    host=os.getenv("SELLER_PARSER_DB_HOST", "81.30.105.134"),
    port=int(os.getenv("SELLER_PARSER_DB_PORT", "5402")),
    database=os.getenv("SELLER_PARSER_DB_NAME", "avito_zamer"),
    user=os.getenv("SELLER_PARSER_DB_USER", "admin"),
    password=os.getenv("SELLER_PARSER_DB_PASSWORD", "Password123"),
)


async def main():
    print("Загрузка кэша из БД...")
    cache = await load_existing_items_cache(DB_SETTINGS)
    
    print(f"Чтение JSON файлов из {RESULTS_DIR}...")
    all_ids = set()
    for json_file in RESULTS_DIR.glob("*.json"):
        data = json.loads(json_file.read_text(encoding="utf-8"))
        item_ids = data.get("item_ids", []) or []
        for item_id in item_ids:
            if item_id is not None:
                all_ids.add(int(item_id))
    
    print("Фильтрация новых ID...")
    new_ids = sorted([item_id for item_id in all_ids if item_id not in cache._known_ids])
    
    print(f"Сохранение в {OUTPUT_FILE}...")
    OUTPUT_FILE.write_text("\n".join(map(str, new_ids)) + "\n", encoding="utf-8")
    
    print(f"Готово! Найдено {len(new_ids)} новых ID")


if __name__ == "__main__":
    asyncio.run(main())


