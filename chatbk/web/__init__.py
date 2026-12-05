"""Локальный веб-интерфейс и HTTP-сервер «Чат БК»."""

from __future__ import annotations

from chatbk.web.server import ChatBKServer, create_server, get_web_resource_dir

__all__ = ["ChatBKServer", "create_server", "get_web_resource_dir"]
