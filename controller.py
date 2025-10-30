"""Простой контроллер для циклического запуска парсера в Docker."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence


BASE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = Path(os.getenv("SELLER_PARSER_RESULTS_DIR") or (BASE_DIR / "results"))
STATE_DIR = Path(os.getenv("SELLER_CONTROLLER_STATE_DIR") or (BASE_DIR / "controller_state"))
LOG_DIR = Path(os.getenv("SELLER_CONTROLLER_LOG_DIR") or (BASE_DIR / "logs"))
LINKS_FILE = Path(os.getenv("SELLER_PARSER_LINKS_FILE") or (BASE_DIR / "links.txt"))

STATE_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)
RESULTS_DIR.mkdir(exist_ok=True)

CONTROLLER_LOG_PATH = LOG_DIR / "controller.log"
RUNNER_LOG_PATH = LOG_DIR / "runner.log"


def load_lines(path: Path) -> list[str]:
    if not path.exists():
        logging.warning("Файл %s не найден, список продавцов пуст", path)
        return []
    with path.open("r", encoding="utf-8") as file:
        return [line.strip() for line in file if line.strip() and not line.strip().startswith("#")]


def seller_slug(url: str) -> str:
    from urllib.parse import urlparse
    import re

    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    slug = path.split("/")[-1] if path else "seller"
    slug = slug.split("?")[0]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", slug) or "seller"
    return slug


def collect_pending_sellers(urls: Sequence[str], results_dir: Path) -> list[str]:
    pending: list[str] = []
    for url in urls:
        slug = seller_slug(url)
        result_path = results_dir / f"{slug}.json"
        if not result_path.exists():
            pending.append(url)
            continue
        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception:
            logging.warning("Не удалось прочитать %s, отправляем продавца на повтор", result_path)
            pending.append(url)
            continue
        if not data.get("is_complete", False):
            pending.append(url)
    return pending


class Controller:
    def __init__(self) -> None:
        interval_env = int(os.getenv("SELLER_CONTROLLER_INTERVAL_SECONDS", "3600") or 3600)
        self.interval_seconds = max(60, interval_env)
        self.concurrency = int(os.getenv("SELLER_PARSER_CONCURRENCY", "0") or 0) or 1
        self.display_base = int(os.getenv("PLAYWRIGHT_DISPLAY_BASE", "100") or 100)
        self.screen_spec = os.getenv("PLAYWRIGHT_SCREEN_SPEC", "1280x720x24")
        self._xvfb_processes: list[subprocess.Popen] = []
        self._display_pool: list[str] = []
        self._stop_event = threading.Event()
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[
                logging.FileHandler(CONTROLLER_LOG_PATH, encoding="utf-8"),
                logging.StreamHandler(sys.stdout),
            ],
        )
        logging.info(
            "Контроллер инициализирован: interval=%s c, concurrency=%s", self.interval_seconds, self.concurrency
        )

    def run(self) -> None:
        self._setup_signal_handlers()
        self._start_xvfb_pool()
        try:
            while not self._stop_event.is_set():
                self._run_cycle()
                if self._stop_event.wait(self.interval_seconds):
                    break
        finally:
            self._stop_xvfb_pool()
            logging.info("Контроллер остановлен")

    def _setup_signal_handlers(self) -> None:
        def handle_signal(_signo, _frame):
            logging.info("Получен сигнал завершения, останавливаем контроллер")
            self._stop_event.set()

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

    def _start_xvfb_pool(self) -> None:
        count = self.concurrency
        for index in range(count):
            display = f":{self.display_base + index}"
            process = subprocess.Popen(
                ["Xvfb", display, "-screen", "0", self.screen_spec],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._xvfb_processes.append(process)
            self._display_pool.append(display)
            logging.info("Запустили Xvfb %s (pid=%s)", display, process.pid)

    def _stop_xvfb_pool(self) -> None:
        for process in self._xvfb_processes:
            process.terminate()
        gone, alive = subprocess.wait_procs(self._xvfb_processes, timeout=3)
        for process in alive:
            process.kill()
        logging.info("Xvfb остановлены")

    def _run_cycle(self) -> None:
        started_at = datetime.utcnow().isoformat()
        sellers = load_lines(LINKS_FILE)
        pending = collect_pending_sellers(sellers, RESULTS_DIR)
        if not pending:
            logging.info("Нет продавцов для обработки, ждём следующий цикл")
            self._write_cycle_state(started_at, None, 0, [])
            return

        pending_path = STATE_DIR / "links_pending.txt"
        pending_path.write_text("\n".join(pending), encoding="utf-8")

        env = os.environ.copy()
        env["SELLER_PARSER_LINKS_FILE"] = str(pending_path)
        env["SELLER_PARSER_RESULTS_DIR"] = str(RESULTS_DIR)
        env["SELLER_PARSER_LOG_PATH"] = str(RUNNER_LOG_PATH)
        env["PLAYWRIGHT_DISPLAY_POOL"] = ",".join(self._display_pool)
        env["SELLER_PARSER_CONCURRENCY"] = str(min(len(pending), len(self._display_pool)))
        env.setdefault("PYTHONUNBUFFERED", "1")

        logging.info(
            "Старт цикла: продавцов=%s, дисплеи=%s", len(pending), ", ".join(self._display_pool)
        )

        result = subprocess.run([sys.executable, "runner.py"], env=env, cwd=str(BASE_DIR))
        finished_at = datetime.utcnow().isoformat()
        self._write_cycle_state(started_at, finished_at, result.returncode, pending)
        if result.returncode != 0:
            logging.error("runner.py завершился с кодом %s", result.returncode)
        else:
            logging.info("Цикл завершён успешно")

    def _write_cycle_state(
        self,
        started_at: str,
        finished_at: str | None,
        returncode: int,
        pending: Sequence[str],
    ) -> None:
        timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        state_path = STATE_DIR / f"cycle_{timestamp}.json"
        payload = {
            "started_at": started_at,
            "finished_at": finished_at,
            "pending": pending,
            "returncode": returncode,
        }
        state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    controller = Controller()
    controller.run()


if __name__ == "__main__":
    main()
