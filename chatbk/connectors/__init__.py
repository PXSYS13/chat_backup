"""Connector registry for ChatBK live account sync, watched folders, webhooks, and local DBs."""

from __future__ import annotations

from typing import Any

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorAuthResult,
    ConnectorCapability,
    ConnectorError,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
    HttpError,
    HttpResponse,
    WebhookAuthError,
    serialize_connection_dto,
)
from chatbk.connectors.discord_conn import DiscordBotConnector
from chatbk.connectors.folder_watch import FolderWatchConnector
from chatbk.connectors.http_and_local import (
    HttpFeedConnector,
    ViberDbConnector,
    ingest_webhook_payload,
)
from chatbk.connectors.slack_conn import SlackApiConnector
from chatbk.connectors.telegram_conn import TelegramBotConnector, TelegramMtprotoConnector
from chatbk.connectors.vk_conn import VkApiConnector

CONNECTOR_REGISTRY: dict[str, BaseConnector] = {
    "folder_watch": FolderWatchConnector(),
    "viber_db": ViberDbConnector(),
    "telegram_bot": TelegramBotConnector(),
    "telegram_mtproto": TelegramMtprotoConnector(),
    "discord_bot": DiscordBotConnector(),
    "vk_api": VkApiConnector(),
    "slack_api": SlackApiConnector(),
    "http_feed": HttpFeedConnector(),
}


def has_connector(connector_type: str) -> bool:
    return str(connector_type or "").strip().lower() in CONNECTOR_REGISTRY


def get_connector(connector_type: str) -> BaseConnector:
    key = str(connector_type or "").strip().lower()
    conn = CONNECTOR_REGISTRY.get(key)
    if conn is None:
        raise ValueError(f"Неизвестный тип подключения: {connector_type!r}")
    return conn


def list_connector_capabilities() -> list[dict[str, Any]]:
    """Return serialized ConnectorCapability dicts for GET /api/connectors."""
    return [connector.capability().to_dict() for connector in CONNECTOR_REGISTRY.values()]


__all__ = [
    "BaseConnector",
    "CONNECTOR_REGISTRY",
    "ConnectorAuthResult",
    "ConnectorCapability",
    "ConnectorError",
    "ConnectorFieldSpec",
    "ConnectorSyncResult",
    "ConnectorTestResult",
    "DiscordBotConnector",
    "FolderWatchConnector",
    "HttpClient",
    "HttpError",
    "HttpFeedConnector",
    "HttpResponse",
    "SlackApiConnector",
    "TelegramBotConnector",
    "TelegramMtprotoConnector",
    "ViberDbConnector",
    "VkApiConnector",
    "WebhookAuthError",
    "get_connector",
    "has_connector",
    "ingest_webhook_payload",
    "list_connector_capabilities",
    "serialize_connection_dto",
]
