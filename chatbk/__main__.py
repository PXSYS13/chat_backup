"""Точка входа CLI для локального приложения «Чат БК»."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

from chatbk import __version__
from chatbk.web.server import create_server


def default_data_dir() -> Path:
    """Возвращает каталог хранения архива по умолчанию с учётом CHATBK_DATA_DIR."""
    env_val = os.environ.get("CHATBK_DATA_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return Path.home() / ".chat_backup"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chatbk",
        description="Чат БК — локальный офлайн-архив переписок WhatsApp и Telegram.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Локальный порт (по умолчанию 8765; 0 — выбрать свободный автоматически).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Каталог для базы данных и медиафайлов (или переменная CHATBK_DATA_DIR).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Не открывать браузер автоматически при запуске.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"Чат БК {__version__}",
    )
    return parser


def _ensure_utf8_stdio() -> None:
    """Гарантирует корректный вывод кириллицы в консоли Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    data_dir = (args.data_dir if args.data_dir is not None else default_data_dir()).expanduser()

    # Если запрошен стандартный порт 8765 и он занят — автоматически берём любой свободный.
    requested_port = args.port
    try:
        server = create_server(data_dir=data_dir, host="127.0.0.1", port=requested_port)
    except OSError:
        if requested_port != 0:
            server = create_server(data_dir=data_dir, host="127.0.0.1", port=0)
        else:
            raise

    print("=" * 60)
    print(f"  Чат БК v{__version__} — 100% локальный архив чатов")
    print(f"  Откройте в браузере: {server.url}")
    print(f"  Папка с данными:     {server.data_dir}")
    print("  Сервер слушает только 127.0.0.1 (без доступа в сеть).")
    print("  Для остановки нажмите Ctrl+C.")
    print("=" * 60, flush=True)

    if not args.no_browser:
        def _open_browser() -> None:
            try:
                webbrowser.open(server.url, new=2)
            except Exception:
                pass

        threading.Timer(0.35, _open_browser).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка Чат БК... Готово.", flush=True)
    finally:
        server.shutdown()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
