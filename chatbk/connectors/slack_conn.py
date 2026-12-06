"""Slack Web API connector (stdlib urllib, oldest/cursor pagination, mention resolution, threads)."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import threading
from typing import Any, Mapping

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorCapability,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
    HttpError,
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
from chatbk.parsers.base import classify_media_kind, datetime_from_unix_safe, extract_url_entities

_SLACK_API_BASE = "https://slack.com/api"
_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|([^>]+))?>")
_LINK_RE = re.compile(r"<(https?://[^|>]+)\|([^>]+)>")
_BARE_LINK_RE = re.compile(r"<(https?://[^>]+)>")
_CHANNEL_REF_RE = re.compile(r"<#[C][A-Z0-9]+\|([^>]+)>")


def _slack_token(secrets: Mapping[str, Any]) -> str:
    return str(secrets.get("bot_token") or secrets.get("token") or "").strip()


def _slack_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _slack_ts_float(ts: Any) -> float:
    try:
        return float(str(ts or "0").strip())
    except (TypeError, ValueError):
        return 0.0


def _clean_slack_text(text: str, user_map: Mapping[str, str]) -> str:
    if not text:
        return ""
    res = _MENTION_RE.sub(
        lambda m: f"@{m.group(2) or user_map.get(m.group(1), m.group(1))}",
        text,
    )
    res = _LINK_RE.sub(lambda m: f"{m.group(2)} ({m.group(1)})", res)
    res = _BARE_LINK_RE.sub(lambda m: m.group(1), res)
    res = _CHANNEL_REF_RE.sub(lambda m: f"#{m.group(1)}", res)
    return res.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


class SlackApiConnector(BaseConnector):
    """Incremental Slack Web API connector using stdlib urllib."""

    connector_type = "slack_api"
    platform = "slack"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Slack Web API",
            description=(
                "Сохраняет каналы, треды и личные сообщения рабочего пространства Slack "
                "по курсору времени (auth.test, users.list, conversations.history)."
            ),
            category="api",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=True,
            fields=(
                ConnectorFieldSpec(
                    key="bot_token",
                    label="Slack Token (xoxb- / xoxp-)",
                    type="password",
                    secret=True,
                    required=True,
                    placeholder="xoxb-...",
                ),
                ConnectorFieldSpec(
                    key="channel_ids",
                    label="ID каналов (пусто — все доступные)",
                    type="text",
                    required=False,
                    placeholder="C01234567, D07654321",
                ),
            ),
        )

    def _slack_call(
        self,
        client: HttpClient,
        token: str,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{_SLACK_API_BASE}/{method}"
        data = client.get_json(url, params=params, headers=_slack_headers(token))
        if not isinstance(data, Mapping):
            raise HttpError(f"Slack API ({method}) вернул некорректный ответ.")
        if not data.get("ok"):
            err_code = str(data.get("error") or "unknown_error")
            raise HttpError(f"Slack API ({method}): {err_code}")
        return dict(data)

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        token = _slack_token(secrets)
        if not token:
            return ConnectorTestResult(ok=False, error="Укажите Slack Token (xoxb- или xoxp-).")
        client = http_client or HttpClient()
        try:
            res = self._slack_call(client, token, "auth.test")
        except Exception as exc:
            return ConnectorTestResult(ok=False, error=str(exc))

        team = str(res.get("team") or "Slack")
        user = str(res.get("user") or res.get("user_id") or "")
        return ConnectorTestResult(
            ok=True,
            account_info=f"{team} · {user}" if user else team,
            message=f"Успешное подключение к рабочему пространству Slack «{team}».",
        )

    def _load_users(self, client: HttpClient, token: str) -> dict[str, str]:
        users: dict[str, str] = {}
        next_cursor = ""
        try:
            for _page in range(10):
                params: dict[str, Any] = {"limit": 200}
                if next_cursor:
                    params["cursor"] = next_cursor
                resp = self._slack_call(client, token, "users.list", params)
                for member in resp.get("members") or []:
                    if not isinstance(member, Mapping) or not member.get("id"):
                        continue
                    uid = str(member["id"])
                    profile = member.get("profile") if isinstance(member.get("profile"), Mapping) else {}
                    label = (
                        str(profile.get("display_name") or "").strip()
                        or str(profile.get("real_name") or "").strip()
                        or str(member.get("real_name") or "").strip()
                        or str(member.get("name") or uid).strip()
                    )
                    users[uid] = label
                meta = resp.get("response_metadata") if isinstance(resp.get("response_metadata"), Mapping) else {}
                next_cursor = str(meta.get("next_cursor") or "").strip()
                if not next_cursor:
                    break
        except Exception:
            pass
        return users

    def _discover_channels(
        self,
        client: HttpClient,
        token: str,
        user_map: Mapping[str, str],
        configured_ids: list[str],
    ) -> list[tuple[str, str, str]]:
        """Return list of ``(channel_id, title, chat_type)``."""
        targets: list[tuple[str, str, str]] = []
        listed: dict[str, tuple[str, str]] = {}

        try:
            next_cursor = ""
            for _page in range(10):
                params: dict[str, Any] = {
                    "limit": 200,
                    "types": "public_channel,private_channel,im,mpim",
                    "exclude_archived": "false",
                }
                if next_cursor:
                    params["cursor"] = next_cursor
                resp = self._slack_call(client, token, "conversations.list", params)
                for ch in resp.get("channels") or []:
                    if not isinstance(ch, Mapping) or not ch.get("id"):
                        continue
                    cid = str(ch["id"])
                    if ch.get("is_im"):
                        peer_uid = str(ch.get("user") or "")
                        title = user_map.get(peer_uid) or f"DM {peer_uid or cid}"
                        ctype = "personal"
                    elif ch.get("is_mpim"):
                        title = str(ch.get("name") or f"Group {cid}")
                        ctype = "group"
                    else:
                        title = f"#{ch.get('name') or cid}"
                        ctype = "channel"
                    listed[cid] = (title, ctype)
                meta = resp.get("response_metadata") if isinstance(resp.get("response_metadata"), Mapping) else {}
                next_cursor = str(meta.get("next_cursor") or "").strip()
                if not next_cursor:
                    break
        except Exception:
            if not configured_ids:
                raise

        if configured_ids:
            for cid in configured_ids:
                if cid in listed:
                    title, ctype = listed[cid]
                else:
                    title, ctype = (f"#{cid}", "channel")
                targets.append((cid, title, ctype))
        else:
            for cid, (title, ctype) in listed.items():
                targets.append((cid, title, ctype))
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
        token = _slack_token(secrets)
        if not token:
            return ConnectorSyncResult(status="error", error_message="Slack Token не задан.")

        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        channel_cursors: dict[str, str] = {
            str(k): str(v) for k, v in (cursor.get("channels") or {}).items() if v
        }
        include_threads = bool(config.get("include_threads", True))
        download_media = bool(config.get("download_media", False))
        configured_ids = parse_id_list(config.get("channel_ids"))

        client = http_client or HttpClient()
        user_map = self._load_users(client, token)

        try:
            channels = self._discover_channels(client, token, user_map, configured_ids)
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

            oldest_ts = channel_cursors.get(cid)
            oldest_float = _slack_ts_float(oldest_ts) if oldest_ts else 0.0
            raw_by_ts: dict[str, dict[str, Any]] = {}
            max_ts_str = oldest_ts or ""
            max_ts_float = oldest_float

            try:
                next_cursor = ""
                for _page in range(20):
                    params: dict[str, Any] = {"channel": cid, "limit": 200}
                    if oldest_ts:
                        params["oldest"] = oldest_ts
                    if next_cursor:
                        params["cursor"] = next_cursor
                    resp = self._slack_call(client, token, "conversations.history", params)
                    batch = resp.get("messages") or []
                    if not isinstance(batch, list) or not batch:
                        break
                    for raw_m in batch:
                        if not isinstance(raw_m, Mapping) or not raw_m.get("ts"):
                            continue
                        ts_str = str(raw_m["ts"])
                        ts_val = _slack_ts_float(ts_str)
                        if oldest_ts and ts_val <= oldest_float:
                            continue
                        raw_by_ts[ts_str] = dict(raw_m)
                        if ts_val > max_ts_float:
                            max_ts_float = ts_val
                            max_ts_str = ts_str

                        if include_threads and int(raw_m.get("reply_count") or 0) > 0:
                            try:
                                rep_resp = self._slack_call(
                                    client,
                                    token,
                                    "conversations.replies",
                                    {"channel": cid, "ts": ts_str, "limit": 200},
                                )
                                for rep_m in rep_resp.get("messages") or []:
                                    if not isinstance(rep_m, Mapping) or not rep_m.get("ts"):
                                        continue
                                    r_ts = str(rep_m["ts"])
                                    r_val = _slack_ts_float(r_ts)
                                    if r_ts not in raw_by_ts:
                                        raw_by_ts[r_ts] = dict(rep_m)
                                    if r_val > max_ts_float:
                                        max_ts_float = r_val
                                        max_ts_str = r_ts
                            except Exception:
                                pass

                    meta = resp.get("response_metadata") if isinstance(resp.get("response_metadata"), Mapping) else {}
                    next_cursor = str(meta.get("next_cursor") or "").strip()
                    if not next_cursor or not resp.get("has_more"):
                        break
            except Exception as exc:
                errors.append(f"Канал {cid}: {exc}")
                continue

            if max_ts_str:
                channel_cursors[cid] = max_ts_str

            if not raw_by_ts:
                continue

            sorted_raw = sorted(raw_by_ts.values(), key=lambda m: _slack_ts_float(m.get("ts")))
            ext_chat_id = f"slack_api:{cid}"
            media_url_map: dict[str, str] = {}
            participants: list[str] = []
            seen_parts: set[str] = set()
            msgs: list[Message] = []

            for raw_m in sorted_raw:
                ts_str = str(raw_m["ts"])
                uid = str(raw_m.get("user") or raw_m.get("bot_id") or "").strip()
                author = (
                    user_map.get(uid)
                    or str(raw_m.get("username") or "").strip()
                    or (f"Slack #{uid}" if uid else "Slack")
                )
                if author and author not in seen_parts and len(seen_parts) < 200:
                    seen_parts.add(author)
                    participants.append(author)

                dt_utc = datetime_from_unix_safe(_slack_ts_float(ts_str)) or datetime.now(timezone.utc)
                edited_dt: datetime | None = None
                if isinstance(raw_m.get("edited"), Mapping) and raw_m["edited"].get("ts"):
                    edited_dt = datetime_from_unix_safe(_slack_ts_float(raw_m["edited"]["ts"]))

                text = _clean_slack_text(str(raw_m.get("text") or ""), user_map)
                subtype = str(raw_m.get("subtype") or "").lower()
                msg_type = MessageType.TEXT
                if subtype in ("channel_join", "channel_leave", "channel_topic", "channel_purpose"):
                    msg_type = MessageType.SYSTEM
                elif subtype in ("tombstone", "message_deleted"):
                    msg_type = MessageType.DELETED

                media_items: list[MediaItem] = []
                for fobj in raw_m.get("files") or []:
                    if not isinstance(fobj, Mapping):
                        continue
                    fname = str(fobj.get("name") or fobj.get("title") or f"file_{fobj.get('id', '0')}")
                    kind, guessed_mime = classify_media_kind(fname)
                    furl = str(fobj.get("url_private_download") or fobj.get("url_private") or "").strip()
                    src_key: str | None = None
                    if download_media and furl:
                        src_key = f"slack/{cid}/{ts_str}/{fname}"
                        media_url_map[src_key] = furl
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=src_key,
                            mime_type=fobj.get("mimetype") or guessed_mime,
                            size_bytes=fobj.get("size"),
                            missing=src_key is None,
                            missing_reason=None if src_key else "Внешний файл Slack",
                        )
                    )
                if media_items and msg_type == MessageType.TEXT:
                    msg_type = MessageType.MEDIA

                reply_to: str | None = None
                thread_ts = str(raw_m.get("thread_ts") or "").strip()
                if thread_ts and thread_ts != ts_str:
                    reply_to = thread_ts

                reactions: list[Reaction] = []
                for rx in raw_m.get("reactions") or []:
                    if not isinstance(rx, Mapping) or not rx.get("name"):
                        continue
                    rx_users = [user_map.get(str(u), str(u)) for u in (rx.get("users") or [])]
                    reactions.append(
                        Reaction(
                            emoji=f":{rx['name']}:",
                            count=int(rx.get("count") or len(rx_users) or 1),
                            authors=rx_users,
                        )
                    )

                if not text and not media_items:
                    continue

                msgs.append(
                    Message(
                        source=Source.SLACK,
                        chat_id=ext_chat_id,
                        msg_id=ts_str,
                        timestamp_utc=dt_utc,
                        author=author,
                        author_id=uid or None,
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
                            source=Source.SLACK,
                            external_id=ext_chat_id,
                            title=title,
                            chat_type=chat_type,
                            participants=participants,
                        ),
                        messages=iter(msgs),
                        media_opener=(
                            download_url_media_opener(
                                media_url_map, client, headers=_slack_headers(token)
                            )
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
            source_name="slack",
            input_name=str(connection.get("name") or "Slack API"),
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
