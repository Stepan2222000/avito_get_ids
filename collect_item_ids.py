"""Сбор идентификаторов объявлений из JSON-файлов seller_parser."""

from __future__ import annotations

import json
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = BASE_DIR / "results"
OUTPUT_PATH = BASE_DIR / "collected_item_ids.txt"


def _iter_json_files(directory: Path) -> list[Path]:
    if not directory.exists():
        raise FileNotFoundError(f"Каталог с результатами не найден: {directory}")
    return sorted(path for path in directory.glob("*.json") if path.is_file())


def collect_item_ids() -> list[str]:
    item_ids: set[str] = set()
    for json_path in _iter_json_files(RESULTS_DIR):
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Не удалось прочитать {json_path}: {exc}") from exc

        raw_ids = data.get("item_ids") or []
        for value in raw_ids:
            if value is None:
                continue
            item_ids.add(str(value))
    return sorted(item_ids, key=int)


def main() -> None:
    ids = collect_item_ids()
    OUTPUT_PATH.write_text("\n".join(ids), encoding="utf-8")
    print(f"Собрано {len(ids)} уникальных ID. Файл: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
