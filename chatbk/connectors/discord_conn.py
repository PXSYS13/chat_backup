"""Discord Bot REST API v10 connector (stdlib urllib, snowflake cursor pagination, 429 handling)."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
from typing import Any, Mapping

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorCapability,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
    download_url_media_opener,
    parse_id_list,
)
from chatbk.core.db import ArchiveDB
from chatbk.core.importer import import_parsed_chats
from chatbk.core.media import MediaStore
from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Reaction,
    Source,
)
from chatbk.parsers.base import classify_media_kind, extract_url_entities, parse_flexible_datetime

_DISCORD_API_BASE = "https://discord.com/api/v10"
_TEXT_CHANNEL_TYPES = frozenset({0, 5, 10, 11, 12, 1, 3})


def _discord_token(secrets: Mapping[str, Any]) -> str:
    tok = str(secrets.get("bot_token") or secrets.get("token") or "").strip()
    if tok.lower().startswith("bot "):
        tok = tok[4:].strip()
    return tok


def _discord_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bot {token}",
        "Accept": "application/json",
    }


def _snowflake_int(val: Any) -> int:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return 0


class DiscordBotConnector(BaseConnector):
    """Incremental Discord Bot REST API v10 connector using stdlib urllib."""

    connector_type = "discord_bot"
    platform = "discord"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Discord Bot API",
            description=(
                "Автоматически сохраняет историю выбранных каналов Discord с учётом "
                "лимитов REST API v10 (429 Retry-After) и вложений."
            ),
            category="api",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=True,
            fields=(
                ConnectorFieldSpec(
                    key="bot_token",
                    label="Discord Bot Token",
                    type="password",
                    secret=True,
                    required=True,
                    placeholder="MT...",
                ),
                ConnectorFieldSpec(
                    key="channel_ids",
                    label="ID каналов (через запятую; пусто — все текстовые каналы серверов)",
                    type="text",
                    required=False,
                    placeholder="112233445566778899, 998877665544332211",
                ),
                ConnectorFieldSpec(
                    key="download_media",
                    label="Сохранять вложения",
                    type="checkbox",
                    default=True,
                ),
            ),
        )

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        token = _discord_token(secrets)
        if not token:
            return ConnectorTestResult(ok=False, error="Укажите Discord Bot Token.")
        client = http_client or HttpClient()
        try:
            me = client.get_json(f"{_DISCORD_API_BASE}/users/@me", headers=_discord_headers(token))
        except Exception as exc:
            return ConnectorTestResult(ok=False, error=str(exc))

        if not isinstance(me, Mapping) or not me.get("id"):
            return ConnectorTestResult(ok=False, error="Discord API вернул некорректный профиль бота.")
        uname = str(me.get("global_name") or me.get("username") or me["id"])
        return ConnectorTestResult(
            ok=True,
            account_info=f"{uname} (id: {me['id']})",
            message=f"Успешное подключение к Discord-боту {uname}.",
        )

    def _discover_channels(
        self,
        client: HttpClient,
        headers: Mapping[str, str],
        configured_ids: list[str],
    ) -> list[tuple[str, str, str]]:
        """Return list of ``(channel_id, title, chat_type)``."""
        targets: list[tuple[str, str, str]] = []
        if configured_ids:
            for cid in configured_ids:
                title = f"Discord #{cid}"
                chat_type = "channel"
                try:
                    ch = client.get_json(f"{_DISCORD_API_BASE}/channels/{cid}", headers=headers)
                    if isinstance(ch, Mapping):
                        name = str(ch.get("name") or "").strip()
                        if name:
                            title = f"#{name}"
                        ctype_num = int(ch.get("type") or 0)
                        if ctype_num == 1:
                            chat_type = "personal"
                        elif ctype_num == 3:
                            chat_type = "group"
                except Exception:
                    pass
                targets.append((cid, title, chat_type))
            return targets

        guilds = client.get_json(f"{_DISCORD_API_BASE}/users/@me/guilds", headers=headers)
        if not isinstance(guilds, list):
            return targets
        for guild in guilds[:20]:
            if not isinstance(guild, Mapping) or not guild.get("id"):
                continue
            gid = str(guild["id"])
            gname = str(guild.get("name") or "").strip()
            try:
                channels = client.get_json(f"{_DISCORD_API_BASE}/guilds/{gid}/channels", headers=headers)
            except Exception:
                continue
            if not isinstance(channels, list):
                continue
            for ch in channels:
                if not isinstance(ch, Mapping) or not ch.get("id"):
                    continue
                if int(ch.get("type") or 0) not in _TEXT_CHANNEL_TYPES:
                    continue
                cname = str(ch.get("name") or ch["id"]).strip()
                title = f"{gname} · #{cname}" if gname else f"#{cname}"
                targets.append((str(ch["id"]), title, "channel"))
        return targets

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
        token = _discord_token(secrets)
        if not token:
            return ConnectorSyncResult(status="error", error_message="Discord Bot Token не задан.")

        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        channel_cursors: dict[str, str] = {
            str(k): str(v) for k, v in (cursor.get("channels") or {}).items() if v
        }
        download_media = bool(config.get("download_media", True))
        max_per_channel = max(10, min(5000, int(config.get("max_messages_per_channel") or 500)))
        configured_ids = parse_id_list(config.get("channel_ids"))

        client = http_client or HttpClient()
        headers = _discord_headers(token)

        try:
            channels = self._discover_channels(client, headers, configured_ids)
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        if not channels:
            return ConnectorSyncResult(
                status="success",
                new_cursor={"channels": channel_cursors},
                details={"channels_checked": 0},
            )

        parsed_chats: list[ParsedChat] = []
        errors: list[str] = []

        for cid, title, chat_type in channels:
            if cancel_event is not None and cancel_event.is_set():
                return ConnectorSyncResult(status="cancelled", new_cursor={"channels": channel_cursors})

            after_id = channel_cursors.get(cid)
            fetched_raw: list[dict[str, Any]] = []
            max_sf = _snowflake_int(after_id) if after_id else 0

            try:
                cur_after = after_id
                while len(fetched_raw) < max_per_channel:
                    page_limit = min(100, max_per_channel - len(fetched_raw))
                    params: dict[str, Any] = {"limit": page_limit}
                    if cur_after:
                        params["after"] = cur_after
                    batch = client.get_json(
                        f"{_DISCORD_API_BASE}/channels/{cid}/messages",
                        params=params,
                        headers=headers,
                    )
                    if not isinstance(batch, list) or not batch:
                        break
                    batch_sorted = sorted(
                        (m for m in batch if isinstance(m, Mapping) and m.get("id")),
                        key=lambda item: _snowflake_int(item["id"]),
                    )
                    if not batch_sorted:
                        break
                    for item in batch_sorted:
                        fetched_raw.append(dict(item))
                        sf = _snowflake_int(item["id"])
                        if sf > max_sf:
                            max_sf = sf
                    # If no `after` cursor was given on initial sync, stop after latest page (or continue via after)
                    next_after = str(batch_sorted[-1]["id"])
                    if next_after == cur_after or len(batch_sorted) < page_limit:
                        break
                    cur_after = next_after
            except Exception as exc:
                errors.append(f"Канал {cid}: {exc}")
                continue

            if max_sf > 0:
                channel_cursors[cid] = str(max_sf)

            if not fetched_raw:
                continue

            ext_chat_id = f"dc_api:{cid}"
            media_url_map: dict[str, str] = {}
            participants: list[str] = []
            seen_parts: set[str] = set()
            msgs: list[Message] = []

            for raw_m in fetched_raw:
                mid = str(raw_m.get("id") or "")
                author_obj = raw_m.get("author") if isinstance(raw_m.get("author"), Mapping) else {}
                author = str(
                    author_obj.get("global_name")
                    or author_obj.get("username")
                    or "Discord User"
                ).strip()
                author_id = str(author_obj.get("id") or "") or None
                if author and author not in seen_parts and len(seen_parts) < 200:
                    seen_parts.add(author)
                    participants.append(author)

                dt_utc, _ = parse_flexible_datetime(raw_m.get("timestamp"))
                if dt_utc is None:
                    dt_utc = datetime.now(timezone.utc)
                edited_dt: datetime | None = None
                if raw_m.get("edited_timestamp"):
                    edited_dt, _ = parse_flexible_datetime(raw_m.get("edited_timestamp"))

                text = str(raw_m.get("content") or "")
                embeds = raw_m.get("embeds")
                if not text and isinstance(embeds, list):
                    embed_parts: list[str] = []
                    for emb in embeds:
                        if not isinstance(emb, Mapping):
                            continue
                        for key in ("title", "description", "url"):
                            val = str(emb.get(key) or "").strip()
                            if val:
                                embed_parts.append(val)
                    text = "\n".join(embed_parts)

                media_items: list[MediaItem] = []
                msg_type = MessageType.TEXT
                for att in raw_m.get("attachments") or []:
                    if not isinstance(att, Mapping):
                        continue
                    fname = str(att.get("filename") or f"attachment_{att.get('id', '0')}")
                    kind, guessed_mime = classify_media_kind(fname)
                    url = str(att.get("url") or att.get("proxy_url") or "").strip()
                    src_key: str | None = None
                    missing = True
                    missing_reason: str | None = "Скачивание вложений отключено"
                    if download_media and url:
                        src_key = f"dc/{cid}/{mid}/{fname}"
                        media_url_map[src_key] = url
                        missing = False
                        missing_reason = None
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=src_key,
                            mime_type=att.get("content_type") or guessed_mime,
                            width=att.get("width"),
                            height=att.get("height"),
                            missing=missing,
                            missing_reason=missing_reason,
                            size_bytes=att.get("size"),
                        )
                    )
                if media_items:
                    msg_type = MessageType.MEDIA

                stickers = raw_m.get("sticker_items") or []
                if isinstance(stickers, list) and stickers and not text and not media_items:
                    first_st = stickers[0] if isinstance(stickers[0], Mapping) else {}
                    text = f"[Стикер: {first_st.get('name', 'sticker')}]"
                    msg_type = MessageType.STICKER

                reply_to: str | None = None
                ref = raw_m.get("message_reference")
                if isinstance(ref, Mapping) and ref.get("message_id"):
                    reply_to = str(ref["message_id"])

                reactions: list[Reaction] = []
                for rx in raw_m.get("reactions") or []:
                    if not isinstance(rx, Mapping):
                        continue
                    emoji_obj = rx.get("emoji") if isinstance(rx.get("emoji"), Mapping) else {}
                    emoji_name = str(emoji_obj.get("name") or "").strip()
                    if emoji_name:
                        reactions.append(Reaction(emoji=emoji_name, count=int(rx.get("count") or 1)))

                if not text and not media_items:
                    continue

                msgs.append(
                    Message(
                        source=Source.DISCORD,
                        chat_id=ext_chat_id,
                        msg_id=mid,
                        timestamp_utc=dt_utc,
                        author=author,
                        author_id=author_id,
                        text=text,
                        entities=extract_url_entities(text),
                        type=msg_type,
                        reply_to=reply_to,
                        media=media_items,
                        edited=edited_dt,
                        reactions=reactions,
                    )
                )

            if msgs:
                parsed_chats.append(
                    ParsedChat(
                        chat=ChatInfo(
                            source=Source.DISCORD,
                            external_id=ext_chat_id,
                            title=title,
                            chat_type=chat_type,
                            participants=participants,
                        ),
                        messages=iter(msgs),
                        media_opener=(
                            download_url_media_opener(media_url_map, client)
                            if media_url_map
                            else None
                        ),
                    )
                )

        new_cursor = {"channels": channel_cursors}
        if not parsed_chats:
            return ConnectorSyncResult(
                status="error" if errors else "success",
                new_cursor=new_cursor,
                error_message="; ".join(errors[:5]) if errors else None,
                details={"channels_checked": len(channels), "errors": errors[:10]},
            )

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name="discord",
            input_name=str(connection.get("name") or "Discord Bot"),
            connection_id=int(connection["id"]),
            sync_run_id=sync_run_id,
            upsert_by_ext_id=True,
            allow_empty=True,
        )
        return ConnectorSyncResult(
            status="partial" if errors else "success",
            chats_touched=int(res.get("chats", 0)),
            added_messages=int(res.get("added", 0)),
            updated_messages=int(res.get("updated", 0)),
            skipped_duplicates=int(res.get("duplicates", 0)),
            media_saved=int(res.get("media_saved", 0)),
            new_cursor=new_cursor,
            error_message="; ".join(errors[:5]) if errors else None,
            details={"channels_checked": len(channels), "errors": errors[:10]},
        )
