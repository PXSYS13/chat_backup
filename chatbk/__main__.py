"""Точка входа CLI для локального приложения «Чат БК»."""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from chatbk import __version__
from chatbk.web.server import create_server

_CONSOLE_BROWSERS = frozenset({"lynx", "w3m", "links", "elinks", "www-browser"})


def default_data_dir() -> Path:
    """Возвращает каталог хранения архива по умолчанию с учётом CHATBK_DATA_DIR."""
    env_val = os.environ.get("CHATBK_DATA_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    try:
        home = Path.home()
    except RuntimeError:
        home = Path.cwd()
    return home / ".chat_backup"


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
    """Гарантирует корректный вывод кириллицы в консоли на Windows/macOS/Linux."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _safe_print(*args: Any, **kwargs: Any) -> None:
    """Безопасный вывод в консоль (не падает без TTY, например в macOS .app)."""
    try:
        print(*args, **kwargs)
    except OSError:
        pass


def _has_linux_gui_session() -> bool:
    """Проверяет наличие графической сессии (X11/Wayland) на Linux."""
    return bool(os.environ.get("DISPLAY", "").strip() or os.environ.get("WAYLAND_DISPLAY", "").strip())


def open_browser_safely(url: str) -> bool:
    """Пытается открыть URL в графическом браузере; никогда не падает и не перехватывает терминал."""
    if sys.platform.startswith("linux"):
        if not _has_linux_gui_session():
            _safe_print(
                f"  Графическая сессия не найдена — откройте адрес вручную в браузере: {url}",
                flush=True,
            )
            return False

        # На Linux предпочитаем xdg-open в отсоединённом процессе (без шума GTK в консоль),
        # если пользователь не задал собственный $BROWSER.
        if not os.environ.get("BROWSER", "").strip():
            xdg_open = shutil.which("xdg-open")
            if xdg_open:
                try:
                    subprocess.Popen(
                        [xdg_open, url],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return True
                except OSError:
                    pass

        try:
            browser = webbrowser.get()
            browser_name = os.path.basename(str(getattr(browser, "name", "") or "")).lower()
            if browser_name in _CONSOLE_BROWSERS:
                _safe_print(
                    f"  Графический браузер не найден — откройте адрес вручную: {url}",
                    flush=True,
                )
                return False
            if browser.open(url, new=2):
                return True
        except Exception:
            pass

        _safe_print(
            f"  Не удалось автоматически открыть браузер — откройте ссылку вручную: {url}",
            flush=True,
        )
        return False

    try:
        if webbrowser.open(url, new=2):
            return True
    except Exception:
        pass

    _safe_print(
        f"  Не удалось автоматически открыть браузер — откройте ссылку вручную: {url}",
        flush=True,
    )
    return False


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

    _safe_print("=" * 60)
    _safe_print(f"  Чат БК v{__version__} — 100% локальный архив чатов")
    _safe_print(f"  Откройте в браузере: {server.url}")
    _safe_print(f"  Папка с данными:     {server.data_dir}")
    _safe_print("  Сервер слушает только 127.0.0.1 (без доступа в сеть).")
    _safe_print("  Для остановки нажмите Ctrl+C.")
    _safe_print("=" * 60, flush=True)

    browser_timer: threading.Timer | None = None
    if not args.no_browser:
        browser_timer = threading.Timer(0.35, open_browser_safely, args=(server.url,))
        browser_timer.daemon = True
        browser_timer.start()

    prev_sigterm: Any = None
    sigterm_installed = False
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt()

        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            sigterm_installed = True
        except (OSError, ValueError):
            sigterm_installed = False

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _safe_print("\nОстановка Чат БК... Готово.", flush=True)
    finally:
        if browser_timer is not None:
            browser_timer.cancel()
        if sigterm_installed and hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (OSError, ValueError):
                pass
        server.shutdown()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
