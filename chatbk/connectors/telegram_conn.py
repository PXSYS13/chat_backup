"""Telegram connectors: stdlib Telegram Bot API + optional Telethon MTProto user-account sync."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import threading
from typing import Any, Mapping

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorAuthResult,
    ConnectorCapability,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
    HttpError,
    download_url_media_opener,
)
from chatbk.core.db import ArchiveDB
from chatbk.core.importer import import_parsed_chats
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Source,
    TextEntity,
)
from chatbk.core.secrets import SecretStore
from chatbk.parsers.base import classify_media_kind, datetime_from_unix_safe, extract_url_entities

_TG_API_BASE = "https://api.telegram.org"


def _tg_bot_token(secrets: Mapping[str, Any]) -> str:
    return str(secrets.get("bot_token") or secrets.get("token") or "").strip()


def _tg_chat_title(chat_obj: Mapping[str, Any]) -> str:
    title = str(chat_obj.get("title") or "").strip()
    if title:
        return title
    first = str(chat_obj.get("first_name") or "").strip()
    last = str(chat_obj.get("last_name") or "").strip()
    full = f"{first} {last}".strip()
    if full:
        return full
    username = str(chat_obj.get("username") or "").strip()
    if username:
        return f"@{username}"
    return f"Telegram #{chat_obj.get('id', '?')}"


def _tg_sender_info(msg_obj: Mapping[str, Any], chat_obj: Mapping[str, Any]) -> tuple[str, str | None]:
    sender = msg_obj.get("from") or msg_obj.get("sender_chat")
    if isinstance(sender, Mapping):
        if sender.get("title"):
            return str(sender["title"]).strip(), str(sender.get("id") or "") or None
        first = str(sender.get("first_name") or "").strip()
        last = str(sender.get("last_name") or "").strip()
        full = f"{first} {last}".strip()
        if full:
            return full, str(sender.get("id") or "") or None
        if sender.get("username"):
            return f"@{sender['username']}", str(sender.get("id") or "") or None
    sig = str(msg_obj.get("author_signature") or "").strip()
    if sig:
        return sig, None
    return _tg_chat_title(chat_obj), str(chat_obj.get("id") or "") or None


def _tg_forward_label(msg_obj: Mapping[str, Any]) -> str | None:
    origin = msg_obj.get("forward_origin")
    if isinstance(origin, Mapping):
        if isinstance(origin.get("sender_user"), Mapping):
            u = origin["sender_user"]
            return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip() or u.get("username")
        if origin.get("sender_user_name"):
            return str(origin["sender_user_name"])
        if isinstance(origin.get("chat"), Mapping) and origin["chat"].get("title"):
            return str(origin["chat"]["title"])
        if isinstance(origin.get("sender_chat"), Mapping) and origin["sender_chat"].get("title"):
            return str(origin["sender_chat"]["title"])
    if isinstance(msg_obj.get("forward_from"), Mapping):
        u = msg_obj["forward_from"]
        return f"{u.get('first_name', '')} {u.get('last_name', '')}".strip() or u.get("username")
    if msg_obj.get("forward_sender_name"):
        return str(msg_obj["forward_sender_name"])
    if isinstance(msg_obj.get("forward_from_chat"), Mapping) and msg_obj["forward_from_chat"].get("title"):
        return str(msg_obj["forward_from_chat"]["title"])
    return None


def _tg_entities(raw_entities: Any, text: str) -> list[TextEntity]:
    out: list[TextEntity] = []
    if isinstance(raw_entities, list):
        for ent in raw_entities:
            if not isinstance(ent, Mapping):
                continue
            etype = str(ent.get("type") or "").strip()
            offset = int(ent.get("offset") or 0)
            length = int(ent.get("length") or 0)
            if not etype or length <= 0:
                continue
            extra: dict[str, Any] = {}
            if ent.get("url"):
                extra["href"] = str(ent["url"])
            out.append(TextEntity(type=etype, offset=offset, length=length, extra=extra))
    if not out and text:
        return extract_url_entities(text)
    return out


class TelegramBotConnector(BaseConnector):
    """Stdlib Telegram Bot API connector (getMe / getUpdates / getFile) with zero external deps."""

    connector_type = "telegram_bot"
    platform = "telegram"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Telegram Bot API",
            description=(
                "Забирает новые сообщения из каналов и групп, где добавлен ваш бот. "
                "Работает через стандартную библиотеку Python без сторонних пакетов."
            ),
            category="api",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=True,
            fields=(
                ConnectorFieldSpec(
                    key="bot_token",
                    label="Токен бота (от @BotFather)",
                    type="password",
                    secret=True,
                    required=True,
                    placeholder="123456789:AAH...",
                ),
                ConnectorFieldSpec(
                    key="download_media",
                    label="Скачивать вложения (фото, голосовые, файлы)",
                    type="checkbox",
                    default=True,
                ),
            ),
        )

    def _bot_call(
        self,
        client: HttpClient,
        token: str,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        url = f"{_TG_API_BASE}/bot{token}/{method}"
        data = client.get_json(url, params=params)
        if not isinstance(data, Mapping) or not data.get("ok"):
            desc = (data.get("description") if isinstance(data, Mapping) else None) or "Telegram API error"
            raise HttpError(f"Telegram Bot API ({method}): {desc}")
        return data.get("result")

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        token = _tg_bot_token(secrets)
        if not token:
            return ConnectorTestResult(ok=False, error="Укажите токен Telegram-бота (от @BotFather).")
        client = http_client or HttpClient()
        try:
            me = self._bot_call(client, token, "getMe")
        except Exception as exc:
            return ConnectorTestResult(ok=False, error=str(exc))

        username = str((me or {}).get("username") or "").strip()
        first_name = str((me or {}).get("first_name") or "").strip()
        bot_id = (me or {}).get("id")
        label = f"@{username}" if username else (first_name or f"Bot #{bot_id}")
        return ConnectorTestResult(
            ok=True,
            account_info=f"Бот {label} (id: {bot_id})",
            message=f"Успешное подключение к боту {label}.",
        )

    def _resolve_file_url(self, client: HttpClient, token: str, file_id: str) -> str | None:
        try:
            info = self._bot_call(client, token, "getFile", {"file_id": file_id})
        except Exception:
            return None
        file_path = str((info or {}).get("file_path") or "").strip().lstrip("/")
        if not file_path:
            return None
        return f"{_TG_API_BASE}/file/bot{token}/{file_path}"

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
        token = _tg_bot_token(secrets)
        if not token:
            return ConnectorSyncResult(status="error", error_message="Токен Telegram-бота не задан.")

        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        download_media = bool(config.get("download_media", True))
        max_media_mb = max(1, min(100, int(config.get("max_media_mb") or 25)))
        offset = int(cursor.get("offset") or 0)
        client = http_client or HttpClient()

        updates: list[dict[str, Any]] = []
        max_update_id: int | None = None

        try:
            for _page in range(20):
                if cancel_event is not None and cancel_event.is_set():
                    return ConnectorSyncResult(status="cancelled")
                params: dict[str, Any] = {"limit": 100, "timeout": 0}
                if offset > 0:
                    params["offset"] = offset
                batch = self._bot_call(client, token, "getUpdates", params)
                if not isinstance(batch, list) or not batch:
                    break
                for upd in batch:
                    if not isinstance(upd, Mapping):
                        continue
                    uid = int(upd.get("update_id") or 0)
                    if max_update_id is None or uid > max_update_id:
                        max_update_id = uid
                    updates.append(dict(upd))
                if max_update_id is not None:
                    offset = max_update_id + 1
                if len(batch) < 100:
                    break
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        by_chat: dict[str, tuple[ChatInfo, list[Message], dict[str, str]]] = {}

        for upd in updates:
            msg_obj = (
                upd.get("message")
                or upd.get("edited_message")
                or upd.get("channel_post")
                or upd.get("edited_channel_post")
            )
            if not isinstance(msg_obj, Mapping):
                continue
            chat_obj = msg_obj.get("chat")
            if not isinstance(chat_obj, Mapping) or chat_obj.get("id") is None:
                continue

            raw_chat_id = str(chat_obj["id"])
            ext_chat_id = f"tg_bot:{raw_chat_id}"
            raw_ctype = str(chat_obj.get("type") or "private").lower()
            chat_type = "personal" if raw_ctype == "private" else raw_ctype

            if ext_chat_id not in by_chat:
                by_chat[ext_chat_id] = (
                    ChatInfo(
                        source=Source.TELEGRAM,
                        external_id=ext_chat_id,
                        title=_tg_chat_title(chat_obj),
                        chat_type=chat_type,
                    ),
                    [],
                    {},
                )
            chat_info, msg_list, media_url_map = by_chat[ext_chat_id]

            author, author_id = _tg_sender_info(msg_obj, chat_obj)
            if author and author not in chat_info.participants and len(chat_info.participants) < 200:
                chat_info.participants.append(author)

            text = str(msg_obj.get("text") or msg_obj.get("caption") or "")
            raw_ents = msg_obj.get("entities") or msg_obj.get("caption_entities")
            entities = _tg_entities(raw_ents, text)

            dt_utc = datetime_from_unix_safe(msg_obj.get("date")) or datetime.now(timezone.utc)
            edited_dt = (
                datetime_from_unix_safe(msg_obj.get("edit_date"))
                if msg_obj.get("edit_date")
                else None
            )

            reply_to: str | None = None
            rep_obj = msg_obj.get("reply_to_message")
            if isinstance(rep_obj, Mapping) and rep_obj.get("message_id") is not None:
                reply_to = str(rep_obj["message_id"])

            media_items: list[MediaItem] = []
            msg_type = MessageType.TEXT

            def _attach_tg_file(
                kind: str,
                file_id: str,
                filename: str,
                *,
                mime_type: str | None = None,
                width: int | None = None,
                height: int | None = None,
                duration_sec: float | None = None,
                size_bytes: int | None = None,
            ) -> None:
                src_key: str | None = None
                missing = True
                missing_reason: str | None = "Скачивание медиа отключено"
                if download_media and file_id:
                    file_url = self._resolve_file_url(client, token, file_id)
                    if file_url:
                        src_key = f"tgfile/{file_id}/{filename}"
                        media_url_map[src_key] = file_url
                        missing = False
                        missing_reason = None
                    else:
                        missing_reason = "Не удалось получить ссылку getFile"
                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=filename,
                        source_path=src_key,
                        mime_type=mime_type,
                        width=width,
                        height=height,
                        duration_sec=duration_sec,
                        missing=missing,
                        missing_reason=missing_reason,
                        size_bytes=size_bytes,
                    )
                )

            if isinstance(msg_obj.get("photo"), list) and msg_obj["photo"]:
                best = msg_obj["photo"][-1]
                if isinstance(best, Mapping) and best.get("file_id"):
                    _attach_tg_file(
                        "photo",
                        str(best["file_id"]),
                        f"photo_{msg_obj.get('message_id', '0')}.jpg",
                        mime_type="image/jpeg",
                        width=best.get("width"),
                        height=best.get("height"),
                        size_bytes=best.get("file_size"),
                    )
                    msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("video"), Mapping):
                v = msg_obj["video"]
                fname = str(v.get("file_name") or f"video_{msg_obj.get('message_id', '0')}.mp4")
                _attach_tg_file(
                    "video",
                    str(v.get("file_id") or ""),
                    fname,
                    mime_type=v.get("mime_type") or "video/mp4",
                    width=v.get("width"),
                    height=v.get("height"),
                    duration_sec=v.get("duration"),
                    size_bytes=v.get("file_size"),
                )
                msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("voice"), Mapping):
                vc = msg_obj["voice"]
                _attach_tg_file(
                    "voice",
                    str(vc.get("file_id") or ""),
                    f"voice_{msg_obj.get('message_id', '0')}.ogg",
                    mime_type=vc.get("mime_type") or "audio/ogg",
                    duration_sec=vc.get("duration"),
                    size_bytes=vc.get("file_size"),
                )
                msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("video_note"), Mapping):
                vn = msg_obj["video_note"]
                _attach_tg_file(
                    "round_video",
                    str(vn.get("file_id") or ""),
                    f"round_{msg_obj.get('message_id', '0')}.mp4",
                    mime_type="video/mp4",
                    duration_sec=vn.get("duration"),
                    size_bytes=vn.get("file_size"),
                )
                msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("audio"), Mapping):
                au = msg_obj["audio"]
                fname = str(au.get("file_name") or f"audio_{msg_obj.get('message_id', '0')}.mp3")
                _attach_tg_file(
                    "audio",
                    str(au.get("file_id") or ""),
                    fname,
                    mime_type=au.get("mime_type") or "audio/mpeg",
                    duration_sec=au.get("duration"),
                    size_bytes=au.get("file_size"),
                )
                msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("document"), Mapping):
                doc = msg_obj["document"]
                fname = str(doc.get("file_name") or f"doc_{msg_obj.get('message_id', '0')}")
                kind, guessed_mime = classify_media_kind(fname)
                _attach_tg_file(
                    kind,
                    str(doc.get("file_id") or ""),
                    fname,
                    mime_type=doc.get("mime_type") or guessed_mime,
                    size_bytes=doc.get("file_size"),
                )
                msg_type = MessageType.MEDIA
            elif isinstance(msg_obj.get("sticker"), Mapping):
                st = msg_obj["sticker"]
                emoji = str(st.get("emoji") or "")
                if not text and emoji:
                    text = emoji
                _attach_tg_file(
                    "sticker",
                    str(st.get("file_id") or ""),
                    f"sticker_{msg_obj.get('message_id', '0')}.webp",
                    mime_type="image/webp",
                    width=st.get("width"),
                    height=st.get("height"),
                    size_bytes=st.get("file_size"),
                )
                msg_type = MessageType.STICKER

            if not text and not media_items:
                continue

            msg_list.append(
                Message(
                    source=Source.TELEGRAM,
                    chat_id=ext_chat_id,
                    msg_id=str(msg_obj.get("message_id") or upd.get("update_id") or "0"),
                    timestamp_utc=dt_utc,
                    author=author,
                    author_id=author_id,
                    text=text,
                    entities=entities,
                    type=msg_type,
                    reply_to=reply_to,
                    forwarded_from=_tg_forward_label(msg_obj),
                    media=media_items,
                    edited=edited_dt,
                )
            )

        parsed_chats = [
            ParsedChat(
                chat=chat_info,
                messages=iter(msg_list),
                media_opener=(
                    download_url_media_opener(
                        media_url_map, client, max_bytes=max_media_mb * 1024 * 1024
                    )
                    if media_url_map
                    else None
                ),
            )
            for chat_info, msg_list, media_url_map in by_chat.values()
            if msg_list
        ]

        new_cursor = dict(cursor)
        if max_update_id is not None:
            new_cursor["offset"] = max_update_id + 1

        if not parsed_chats:
            return ConnectorSyncResult(
                status="success",
                chats_touched=0,
                added_messages=0,
                updated_messages=0,
                skipped_duplicates=0,
                media_saved=0,
                new_cursor=new_cursor,
                details={"updates_received": len(updates), "offset": new_cursor.get("offset", 0)},
            )

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name="telegram",
            input_name=str(connection.get("name") or "Telegram Bot"),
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
            details={"updates_received": len(updates), "offset": new_cursor.get("offset", 0)},
        )


def _telethon_available() -> bool:
    return importlib.util.find_spec("telethon") is not None


class TelegramMtprotoConnector(BaseConnector):
    """Optional Telegram MTProto user-account connector (uses telethon when installed)."""

    connector_type = "telegram_mtproto"
    platform = "telegram"

    def capability(self) -> ConnectorCapability:
        avail = _telethon_available()
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Telegram (личный аккаунт · MTProto)",
            description=(
                "Инкрементальная синхронизация личных диалогов и каналов через официальный "
                "MTProto (требуется опциональный пакет telethon)."
            ),
            category="api",
            available=avail,
            missing_dependency=None if avail else "telethon",
            install_hint=None if avail else "pip install telethon",
            supports_auth_flow=True,
            supports_schedule=True,
            requires_secret=True,
            fields=(
                ConnectorFieldSpec(
                    key="api_id",
                    label="API ID (my.telegram.org)",
                    type="text",
                    secret=True,
                    required=True,
                    placeholder="12345678",
                ),
                ConnectorFieldSpec(
                    key="api_hash",
                    label="API Hash",
                    type="password",
                    secret=True,
                    required=True,
                    placeholder="0123456789abcdef...",
                ),
                ConnectorFieldSpec(
                    key="phone",
                    label="Номер телефона",
                    type="text",
                    required=True,
                    placeholder="+79991234567",
                ),
            ),
        )

    @staticmethod
    def _session_path(data_dir: Any, connection_id: int) -> Path:
        base = Path(data_dir) if data_dir is not None else Path.cwd()
        sess_dir = safe_fs_path(base / "sessions")
        sess_dir.mkdir(parents=True, exist_ok=True)
        return sess_dir / f"tg_mtproto_{int(connection_id)}"

    @staticmethod
    def _extract_api_creds(config: Mapping[str, Any], secrets: Mapping[str, Any]) -> tuple[int, str]:
        raw_id = secrets.get("api_id") or config.get("api_id") or ""
        api_hash = str(secrets.get("api_hash") or "").strip()
        try:
            api_id = int(str(raw_id).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Укажите корректный числовой API ID (с my.telegram.org).") from exc
        if api_id <= 0 or not api_hash:
            raise ValueError("Укажите API ID и API Hash (с my.telegram.org).")
        return api_id, api_hash

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        if not _telethon_available():
            return ConnectorTestResult(
                ok=False,
                error=(
                    "Опциональная библиотека telethon не установлена. "
                    "Установите её командой: pip install telethon"
                ),
            )
        try:
            self._extract_api_creds(config, secrets)
        except ValueError as exc:
            return ConnectorTestResult(ok=False, error=str(exc))
        return ConnectorTestResult(
            ok=True,
            account_info="Telethon готов к авторизации / синхронизации",
            message="Учётные данные API ID / API Hash заполнены, библиотека telethon доступна.",
        )

    def auth_step(
        self,
        connection: Mapping[str, Any],
        secrets: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        data_dir: Any = None,
        secret_store: SecretStore | None = None,
    ) -> ConnectorAuthResult:
        if not _telethon_available():
            return ConnectorAuthResult(
                ok=False,
                auth_state="unavailable",
                error=(
                    "Опциональная библиотека telethon не установлена. "
                    "Установите её командой: pip install telethon"
                ),
            )

        action = str(payload.get("action") or "").strip().lower()
        config = connection.get("config") or {}
        conn_id = int(connection["id"])
        session_file = self._session_path(data_dir, conn_id)

        if action == "logout":
            for suffix in ("", ".session", ".session-journal"):
                p = Path(f"{session_file}{suffix}")
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            return ConnectorAuthResult(
                ok=True,
                auth_state="unauthenticated",
                message="Локальная сессия Telegram удалена.",
            )

        try:
            api_id, api_hash = self._extract_api_creds(config, secrets)
        except ValueError as exc:
            return ConnectorAuthResult(
                ok=False,
                auth_state=str(connection.get("auth_state") or "unauthenticated"),
                error=str(exc),
            )

        phone = str(payload.get("phone") or config.get("phone") or "").strip()
        code = str(payload.get("code") or "").strip()
        password = str(payload.get("password") or "")
        secret_ref = connection.get("secret_ref")

        async def _run_auth() -> ConnectorAuthResult:
            from telethon import TelegramClient  # type: ignore[import-not-found]
            from telethon.errors import SessionPasswordNeededError  # type: ignore[import-not-found]

            client = TelegramClient(str(session_file), api_id, api_hash)
            await client.connect()
            try:
                if await client.is_user_authorized():
                    me = await client.get_me()
                    label = getattr(me, "username", None) or getattr(me, "first_name", "") or str(me.id)
                    return ConnectorAuthResult(
                        ok=True,
                        auth_state="authorized",
                        message=f"Аккаунт {label} уже авторизован.",
                        account_info={"id": me.id, "label": label},
                    )

                if action == "send_code":
                    if not phone:
                        return ConnectorAuthResult(
                            ok=False,
                            auth_state="unauthenticated",
                            error="Укажите номер телефона для отправки кода.",
                        )
                    sent = await client.send_code_request(phone)
                    if secret_store is not None and secret_ref:
                        merged = dict(secrets)
                        merged["phone_code_hash"] = sent.phone_code_hash
                        merged["auth_phone"] = phone
                        secret_store.set_secret(str(secret_ref), merged)
                    return ConnectorAuthResult(
                        ok=True,
                        auth_state="awaiting_code",
                        message="Код подтверждения отправлен в Telegram. Введите его ниже.",
                    )

                if action == "verify_code":
                    if not code:
                        return ConnectorAuthResult(
                            ok=False,
                            auth_state="awaiting_code",
                            error="Введите код подтверждения из Telegram.",
                        )
                    eff_phone = str(secrets.get("auth_phone") or phone)
                    code_hash = str(secrets.get("phone_code_hash") or "")
                    try:
                        await client.sign_in(phone=eff_phone, code=code, phone_code_hash=code_hash or None)
                    except SessionPasswordNeededError:
                        return ConnectorAuthResult(
                            ok=True,
                            auth_state="awaiting_2fa",
                            message="Включена двухфакторная защита. Введите облачный пароль Telegram.",
                        )
                    me = await client.get_me()
                    label = getattr(me, "username", None) or getattr(me, "first_name", "") or str(me.id)
                    return ConnectorAuthResult(
                        ok=True,
                        auth_state="authorized",
                        message=f"Вход выполнен: {label}.",
                        account_info={"id": me.id, "label": label},
                    )

                if action == "verify_2fa":
                    if not password:
                        return ConnectorAuthResult(
                            ok=False,
                            auth_state="awaiting_2fa",
                            error="Введите облачный пароль 2FA.",
                        )
                    await client.sign_in(password=password)
                    me = await client.get_me()
                    label = getattr(me, "username", None) or getattr(me, "first_name", "") or str(me.id)
                    return ConnectorAuthResult(
                        ok=True,
                        auth_state="authorized",
                        message=f"Вход с 2FA выполнен: {label}.",
                        account_info={"id": me.id, "label": label},
                    )

                return ConnectorAuthResult(
                    ok=False,
                    auth_state=str(connection.get("auth_state") or "unauthenticated"),
                    error=f"Неизвестное действие авторизации: {action}",
                )
            finally:
                await client.disconnect()

        try:
            return asyncio.run(_run_auth())
        except Exception as exc:
            return ConnectorAuthResult(
                ok=False,
                auth_state=str(connection.get("auth_state") or "unauthenticated"),
                error=f"Ошибка авторизации Telegram MTProto: {exc}",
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
        if not _telethon_available():
            return ConnectorSyncResult(
                status="error",
                error_message=(
                    "Опциональная библиотека telethon не установлена. "
                    "Выполните pip install telethon и перезапустите Чат БК."
                ),
            )

        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        conn_id = int(connection["id"])
        session_file = self._session_path(data_dir, conn_id)
        try:
            api_id, api_hash = self._extract_api_creds(config, secrets)
        except ValueError as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        dialog_limit = max(1, min(200, int(config.get("dialog_limit") or 40)))
        msg_limit = max(10, min(1000, int(config.get("max_messages_per_dialog") or 200)))
        dialog_cursors: dict[str, int] = {
            str(k): int(v)
            for k, v in (cursor.get("dialogs") or {}).items()
            if isinstance(v, (int, float, str)) and str(v).isdigit()
        }

        async def _fetch_dialogs() -> tuple[list[ParsedChat], dict[str, int]]:
            from telethon import TelegramClient  # type: ignore[import-not-found]

            client = TelegramClient(str(session_file), api_id, api_hash)
            await client.connect()
            try:
                if not await client.is_user_authorized():
                    raise RuntimeError(
                        "Сессия Telegram MTProto не авторизована. Пройдите вход по коду в настройках подключения."
                    )
                parsed_list: list[ParsedChat] = []
                updated_cursors = dict(dialog_cursors)

                async for dialog in client.iter_dialogs(limit=dialog_limit):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    did_str = str(dialog.id)
                    min_id = int(updated_cursors.get(did_str, 0))
                    ext_chat_id = f"tg_mtproto:{did_str}"
                    ctype = "group" if dialog.is_group else ("channel" if dialog.is_channel else "personal")
                    title = str(dialog.name or f"Telegram #{did_str}")

                    msgs: list[Message] = []
                    max_id = min_id
                    async for m in client.iter_messages(dialog.entity, min_id=min_id, limit=msg_limit):
                        if not getattr(m, "id", None):
                            continue
                        mid = int(m.id)
                        if mid > max_id:
                            max_id = mid
                        body = str(getattr(m, "message", None) or "")
                        if not body:
                            continue
                        sender_name = title
                        sender_id: str | None = None
                        if getattr(m, "out", False):
                            sender_name = "Я"
                        elif getattr(m, "sender_id", None) is not None:
                            sender_id = str(m.sender_id)
                            sender_obj = getattr(m, "sender", None)
                            if sender_obj is not None:
                                fn = str(getattr(sender_obj, "first_name", "") or "").strip()
                                ln = str(getattr(sender_obj, "last_name", "") or "").strip()
                                sender_name = f"{fn} {ln}".strip() or str(
                                    getattr(sender_obj, "title", None)
                                    or getattr(sender_obj, "username", None)
                                    or sender_name
                                )
                        dt = getattr(m, "date", None) or datetime.now(timezone.utc)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        reply_to = (
                            str(m.reply_to.reply_to_msg_id)
                            if getattr(m, "reply_to", None) and getattr(m.reply_to, "reply_to_msg_id", None)
                            else None
                        )
                        msgs.append(
                            Message(
                                source=Source.TELEGRAM,
                                chat_id=ext_chat_id,
                                msg_id=str(mid),
                                timestamp_utc=dt.astimezone(timezone.utc),
                                author=sender_name,
                                author_id=sender_id,
                                text=body,
                                entities=extract_url_entities(body),
                                type=MessageType.TEXT,
                                reply_to=reply_to,
                                edited=getattr(m, "edit_date", None),
                            )
                        )
                    if max_id > min_id:
                        updated_cursors[did_str] = max_id
                    if msgs:
                        msgs.sort(key=lambda item: (item.timestamp_utc, int(item.msg_id)))
                        parsed_list.append(
                            ParsedChat(
                                chat=ChatInfo(
                                    source=Source.TELEGRAM,
                                    external_id=ext_chat_id,
                                    title=title,
                                    chat_type=ctype,
                                ),
                                messages=iter(msgs),
                            )
                        )
                return parsed_list, updated_cursors
            finally:
                await client.disconnect()

        try:
            parsed_chats, updated_cursors = asyncio.run(_fetch_dialogs())
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        new_cursor = {"dialogs": updated_cursors}
        if not parsed_chats:
            return ConnectorSyncResult(status="success", new_cursor=new_cursor)

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name="telegram",
            input_name=str(connection.get("name") or "Telegram MTProto"),
            connection_id=conn_id,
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
        )
