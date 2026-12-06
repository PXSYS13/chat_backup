"""Generic HTTP/Webhook JSON feed connector and local Viber Desktop SQLite connector."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
import threading
from typing import Any, Mapping

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorCapability,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
    WebhookAuthError,
)
from chatbk.core.db import ArchiveDB
from chatbk.core.importer import import_parsed_chats
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.models import (
    ChatInfo,
    Message,
    MessageType,
    ParsedChat,
    Source,
)
from chatbk.core.platforms import normalize_platform_slug
from chatbk.core.secrets import SecretStore
from chatbk.parsers.base import ExportFormatError, extract_url_entities, parse_flexible_datetime
from chatbk.parsers.viber import parse_viber_sqlite


def _extract_feed_items(raw_payload: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Normalize JSON dict, list, or NDJSON string/bytes into ``(records, next_cursor)``."""
    data = raw_payload
    if isinstance(raw_payload, (bytes, bytearray)):
        text = bytes(raw_payload).decode("utf-8-sig", errors="replace").strip()
        data = text
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return [], None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # Try NDJSON / JSONL
            items: list[dict[str, Any]] = []
            for line in text.splitlines():
                ln = line.strip()
                if not ln:
                    continue
                obj = json.loads(ln)
                if isinstance(obj, Mapping):
                    items.append(dict(obj))
            return items, None

    if isinstance(data, list):
        return [dict(x) for x in data if isinstance(x, Mapping)], None

    if isinstance(data, Mapping):
        next_cursor = (
            str(data.get("next_cursor") or data.get("cursor") or data.get("next_since") or "").strip()
            or None
        )
        for key in ("messages", "items", "events", "data"):
            val = data.get(key)
            if isinstance(val, list):
                return [dict(x) for x in val if isinstance(x, Mapping)], next_cursor
        # Single message dict
        if any(k in data for k in ("text", "message", "body", "content", "author", "sender", "date", "timestamp")):
            return [dict(data)], next_cursor
        return [], next_cursor

    return [], None


def _records_to_parsed_chats(
    records: list[dict[str, Any]],
    *,
    source_slug: str,
    default_chat_title: str,
    connection_id: int,
) -> tuple[list[ParsedChat], str | None]:
    """Convert generic JSON feed/webhook message records into ParsedChat objects."""
    by_chat: dict[str, tuple[ChatInfo, list[Message]]] = {}
    last_cursor_val: str | None = None

    for idx, rec in enumerate(records):
        chat_title = str(
            rec.get("chat_title")
            or rec.get("chat")
            or rec.get("channel")
            or rec.get("dialog")
            or default_chat_title
            or "Внешняя лента"
        ).strip()
        raw_chat_id = str(rec.get("chat_id") or rec.get("channel_id") or "").strip()
        if raw_chat_id:
            ext_chat_id = f"feed:{connection_id}:{raw_chat_id}"
        else:
            digest = hashlib.sha1(chat_title.lower().encode("utf-8")).hexdigest()[:12]
            ext_chat_id = f"feed:{connection_id}:{digest}"

        chat_type = str(rec.get("chat_type") or "personal").strip().lower()
        if chat_type not in ("personal", "group", "supergroup", "channel"):
            chat_type = "personal"

        if ext_chat_id not in by_chat:
            by_chat[ext_chat_id] = (
                ChatInfo(
                    source=source_slug,
                    external_id=ext_chat_id,
                    title=chat_title,
                    chat_type=chat_type,
                ),
                [],
            )
        chat_info, msg_list = by_chat[ext_chat_id]

        author = str(
            rec.get("author")
            or rec.get("sender")
            or rec.get("from")
            or rec.get("user")
            or "Неизвестный"
        ).strip()
        if author and author not in chat_info.participants and len(chat_info.participants) < 200:
            chat_info.participants.append(author)

        text = str(
            rec.get("text")
            if rec.get("text") is not None
            else (rec.get("message") or rec.get("body") or rec.get("content") or "")
        )
        raw_dt = (
            rec.get("timestamp_utc")
            or rec.get("timestamp_iso")
            or rec.get("timestamp")
            or rec.get("date")
            or rec.get("created_at")
            or rec.get("sent_at")
        )
        dt_utc, src_tz = parse_flexible_datetime(raw_dt)
        if dt_utc is None:
            dt_utc = datetime.now(timezone.utc)

        raw_id = rec.get("id") or rec.get("msg_id") or rec.get("message_id") or rec.get("ext_msg_id")
        if raw_id is not None and str(raw_id).strip():
            ext_msg_id = str(raw_id).strip()
            last_cursor_val = ext_msg_id
        else:
            # Stable synthetic ID (prefixed with synth_ so dedup uses content hash)
            ext_msg_id = f"synth_feed_{int(dt_utc.timestamp())}_{idx}"
            last_cursor_val = dt_utc.isoformat()

        raw_type = str(rec.get("type") or rec.get("msg_type") or "text").strip().lower()
        msg_type = MessageType.TEXT
        for mt in MessageType:
            if mt.value == raw_type:
                msg_type = mt
                break

        reply_to = str(rec.get("reply_to") or "").strip() or None
        forwarded_from = str(rec.get("forwarded_from") or "").strip() or None
        author_id = str(rec.get("author_id") or "").strip() or None

        if not text:
            continue

        msg_list.append(
            Message(
                source=source_slug,
                chat_id=ext_chat_id,
                msg_id=ext_msg_id,
                timestamp_utc=dt_utc,
                source_tz=src_tz,
                author=author,
                author_id=author_id,
                text=text,
                entities=extract_url_entities(text),
                type=msg_type,
                reply_to=reply_to,
                forwarded_from=forwarded_from,
            )
        )

    parsed_chats = [
        ParsedChat(chat=cinfo, messages=iter(mlist))
        for cinfo, mlist in by_chat.values()
        if mlist
    ]
    return parsed_chats, last_cursor_val


def _normalize_header_token(raw_header: str | None) -> str:
    val = str(raw_header or "").strip()
    if val.lower().startswith("bearer "):
        return val[7:].strip()
    return val


def ingest_webhook_payload(
    db: ArchiveDB,
    media_store: MediaStore,
    secret_store: SecretStore,
    connection_id: int,
    payload: Any,
    header_token: str | None = None,
) -> dict[str, Any]:
    """Authenticate and ingest a push webhook payload for an ``http_feed`` connection."""
    conn = db.get_connection(connection_id)
    if conn is None:
        raise ValueError(f"Подключение с ID {connection_id} не найдено.")
    if str(conn.get("connector_type") or "") != "http_feed":
        raise ValueError("Указанное подключение не является HTTP/Webhook источником.")

    secrets = secret_store.get_secret(conn.get("secret_ref")) or {}
    expected_token = str(secrets.get("auth_token") or secrets.get("token") or "").strip()
    if expected_token:
        provided = _normalize_header_token(header_token)
        if not provided:
            raise WebhookAuthError("Отсутствует заголовок авторизации X-ChatBK-Token.", status_code=401)
        if not hmac.compare_digest(provided, expected_token):
            raise WebhookAuthError("Неверный токен X-ChatBK-Token.", status_code=403)

    config = conn.get("config") or {}
    source_slug = normalize_platform_slug(
        str(config.get("custom_source") or config.get("source_slug") or conn.get("platform") or "generic")
    )
    default_title = str(config.get("chat_title") or conn.get("name") or "Webhook")

    run_id = db.create_sync_run(int(conn["id"]), trigger="webhook")
    try:
        records, explicit_cursor = _extract_feed_items(payload)
        parsed_chats, inferred_cursor = _records_to_parsed_chats(
            records,
            source_slug=source_slug,
            default_chat_title=default_title,
            connection_id=int(conn["id"]),
        )
        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name=source_slug,
            input_name=f"Webhook: {conn['name']}",
            connection_id=int(conn["id"]),
            sync_run_id=run_id,
            upsert_by_ext_id=True,
            allow_empty=True,
        )
        new_cursor = dict(conn.get("cursor") or {})
        next_since = explicit_cursor or inferred_cursor
        if next_since:
            new_cursor["since"] = next_since

        added = int(res.get("added", 0))
        updated = int(res.get("updated", 0))
        dups = int(res.get("duplicates", 0))
        media_saved = int(res.get("media_saved", 0))
        chats_touched = int(res.get("chats", 0))

        db.finish_sync_run(
            run_id,
            status="success",
            chats_touched=chats_touched,
            added_messages=added,
            skipped_duplicates=dups,
            media_saved=media_saved,
            details={"records_received": len(records), "updated_messages": updated},
        )
        db.record_connection_result(
            int(conn["id"]),
            status="success",
            added_messages=added,
            error=None,
            next_run_at=conn.get("next_run_at"),
            cursor=new_cursor,
        )
        return {
            "ok": True,
            "run_id": run_id,
            "connection_id": int(conn["id"]),
            "chats_touched": chats_touched,
            "added_messages": added,
            "updated_messages": updated,
            "skipped_duplicates": dups,
            "media_saved": media_saved,
        }
    except Exception as exc:
        db.finish_sync_run(run_id, status="error", error_message=str(exc))
        db.record_connection_result(
            int(conn["id"]),
            status="error",
            error=str(exc),
            next_run_at=conn.get("next_run_at"),
        )
        raise


class HttpFeedConnector(BaseConnector):
    """Polls a JSON/NDJSON HTTP feed and supports push delivery via /api/webhooks/<id>."""

    connector_type = "http_feed"
    platform = "generic"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="HTTP-лента / локальный Webhook",
            description=(
                "Опрашивает ваш JSON/NDJSON-источник по расписанию или принимает входящие "
                "сообщения на локальный Webhook Чат БК."
            ),
            category="webhook",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=False,
            fields=(
                ConnectorFieldSpec(
                    key="feed_url",
                    label="URL JSON/NDJSON-ленты (необязательно для Webhook)",
                    type="text",
                    required=False,
                    placeholder="http://127.0.0.1:9000/messages.json",
                ),
                ConnectorFieldSpec(
                    key="auth_token",
                    label="Токен авторизации (Bearer / X-ChatBK-Token)",
                    type="password",
                    secret=True,
                    required=False,
                    placeholder="Секретный ключ",
                ),
                ConnectorFieldSpec(
                    key="chat_title",
                    label="Название чата по умолчанию",
                    type="text",
                    required=False,
                    placeholder="Внешняя лента",
                ),
            ),
        )

    @staticmethod
    def _auth_headers(secrets: Mapping[str, Any]) -> dict[str, str]:
        token = str(secrets.get("auth_token") or secrets.get("token") or "").strip()
        if not token:
            return {"Accept": "application/json"}
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "X-ChatBK-Token": token,
        }

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        feed_url = str(config.get("feed_url") or config.get("url") or "").strip()
        if not feed_url:
            return ConnectorTestResult(
                ok=True,
                account_info="Режим входящего Webhook активен",
                message="URL ленты не указан — подключение готово принимать входящие POST JSON на локальный Webhook.",
            )
        client = http_client or HttpClient()
        try:
            resp = client.request("GET", feed_url, headers=self._auth_headers(secrets))
            records, _ = _extract_feed_items(resp.body)
        except Exception as exc:
            return ConnectorTestResult(ok=False, error=str(exc))
        return ConnectorTestResult(
            ok=True,
            account_info=f"Лента доступна ({len(records)} записей)",
            message=f"HTTP-лента отвечает (HTTP {resp.status}), распознано записей: {len(records)}.",
        )

    def sync(
        self,
        db: ArchiveDB,
        media_store: MediaStore,
        connection: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        sync_run_id: int | None = None,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConnectorSyncResult:
        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        feed_url = str(config.get("feed_url") or config.get("url") or "").strip()
        if not feed_url:
            return ConnectorSyncResult(
                status="success",
                new_cursor=cursor,
                details={"mode": "webhook_only"},
            )

        client = http_client or HttpClient()
        params: dict[str, Any] = {}
        if cursor.get("since"):
            params["since"] = str(cursor["since"])

        try:
            resp = client.request(
                "GET",
                feed_url,
                params=params or None,
                headers=self._auth_headers(secrets),
            )
            records, explicit_cursor = _extract_feed_items(resp.body)
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        source_slug = normalize_platform_slug(
            str(config.get("custom_source") or config.get("source_slug") or connection.get("platform") or "generic")
        )
        default_title = str(config.get("chat_title") or connection.get("name") or "Внешняя лента")
        parsed_chats, inferred_cursor = _records_to_parsed_chats(
            records,
            source_slug=source_slug,
            default_chat_title=default_title,
            connection_id=int(connection["id"]),
        )
        new_cursor = dict(cursor)
        next_since = explicit_cursor or inferred_cursor
        if next_since:
            new_cursor["since"] = next_since

        if not parsed_chats:
            return ConnectorSyncResult(
                status="success",
                new_cursor=new_cursor,
                details={"records_received": len(records)},
            )

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name=source_slug,
            input_name=str(connection.get("name") or feed_url),
            connection_id=int(connection["id"]),
            sync_run_id=sync_run_id,
            upsert_by_ext_id=True,
            allow_empty=True,
        )
        return ConnectorSyncResult(
            status="success",
            chats_touched=int(res.get("chats", 0)),
            added_messages=int(res.get("added", 0)),
            updated_messages=int(res.get("updated", 0)),
            skipped_duplicates=int(res.get("duplicates", 0)),
            media_saved=int(res.get("media_saved", 0)),
            new_cursor=new_cursor,
            details={"records_received": len(records)},
        )


class ViberDbConnector(BaseConnector):
    """Read-only incremental connector for local Viber Desktop SQLite database (viber.db)."""

    connector_type = "viber_db"
    platform = "viber"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Viber Desktop (локальная база viber.db)",
            description=(
                "Читает локальную базу Viber Desktop строго в режиме «только чтение» "
                "и инкрементально догружает новые сообщения по EventID."
            ),
            category="local",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=False,
            fields=(
                ConnectorFieldSpec(
                    key="db_path",
                    label="Путь к viber.db",
                    type="path",
                    required=True,
                    placeholder=r"C:\Users\Name\AppData\Roaming\ViberPC\79990000000\viber.db",
                ),
            ),
        )

    @staticmethod
    def _resolve_db_path(config: Mapping[str, Any]) -> str:
        return str(config.get("db_path") or config.get("path") or "").strip()

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        raw_path = self._resolve_db_path(config)
        if not raw_path:
            return ConnectorTestResult(ok=False, error="Укажите путь к файлу viber.db.")
        db_file = Path(raw_path)
        sf = safe_fs_path(db_file)
        if not sf.is_file():
            return ConnectorTestResult(ok=False, error=f"Файл viber.db не найден: {db_file}")
        try:
            chats, max_event_id = parse_viber_sqlite(db_file, min_event_id=0)
        except ExportFormatError as exc:
            return ConnectorTestResult(ok=False, error=exc.user_message)
        except Exception as exc:
            return ConnectorTestResult(ok=False, error=f"Не удалось прочитать viber.db: {exc}")

        return ConnectorTestResult(
            ok=True,
            account_info=f"База Viber доступна ({len(chats)} чатов, max EventID: {max_event_id})",
            message=f"Файл viber.db успешно проверен: найдено чатов {len(chats)}.",
        )

    def sync(
        self,
        db: ArchiveDB,
        media_store: MediaStore,
        connection: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        sync_run_id: int | None = None,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConnectorSyncResult:
        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        raw_path = self._resolve_db_path(config)
        if not raw_path:
            return ConnectorSyncResult(status="error", error_message="Путь к viber.db не указан.")

        db_file = Path(raw_path)
        if not safe_fs_path(db_file).is_file():
            return ConnectorSyncResult(status="error", error_message=f"Файл viber.db не найден: {db_file}")

        min_event_id = int(cursor.get("last_event_id") or 0)
        try:
            parsed_chats, max_event_id = parse_viber_sqlite(db_file, min_event_id=min_event_id)
        except ExportFormatError as exc:
            return ConnectorSyncResult(status="error", error_message=exc.user_message)
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=f"Ошибка чтения viber.db: {exc}")

        new_cursor = dict(cursor)
        if max_event_id > min_event_id:
            new_cursor["last_event_id"] = max_event_id

        if not parsed_chats:
            return ConnectorSyncResult(
                status="success",
                new_cursor=new_cursor,
                details={"last_event_id": new_cursor.get("last_event_id", min_event_id)},
            )

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name=Source.VIBER.value,
            input_name=str(connection.get("name") or db_file.name),
            connection_id=int(connection["id"]),
            sync_run_id=sync_run_id,
            upsert_by_ext_id=True,
            allow_empty=True,
        )
        return ConnectorSyncResult(
            status="success",
            chats_touched=int(res.get("chats", 0)),
            added_messages=int(res.get("added", 0)),
            updated_messages=int(res.get("updated", 0)),
            skipped_duplicates=int(res.get("duplicates", 0)),
            media_saved=int(res.get("media_saved", 0)),
            new_cursor=new_cursor,
            details={"last_event_id": new_cursor.get("last_event_id", min_event_id)},
        )
