"""VK API (v5.199) incremental messages connector using stdlib urllib."""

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
    Source,
)
from chatbk.parsers.base import classify_media_kind, datetime_from_unix_safe, extract_url_entities

_VK_API_BASE = "https://api.vk.com/method"
_VK_API_VERSION = "5.199"


def _vk_token(secrets: Mapping[str, Any]) -> str:
    return str(secrets.get("access_token") or secrets.get("token") or "").strip()


def _extract_vk_profiles(payload: Mapping[str, Any], names_map: dict[int, str]) -> None:
    for prof in payload.get("profiles") or []:
        if not isinstance(prof, Mapping) or prof.get("id") is None:
            continue
        uid = int(prof["id"])
        fn = str(prof.get("first_name") or "").strip()
        ln = str(prof.get("last_name") or "").strip()
        full = f"{fn} {ln}".strip()
        if full:
            names_map[uid] = full
    for grp in payload.get("groups") or []:
        if not isinstance(grp, Mapping) or grp.get("id") is None:
            continue
        gid = -abs(int(grp["id"]))
        gname = str(grp.get("name") or "").strip()
        if gname:
            names_map[gid] = gname


def _best_vk_photo_url(photo_obj: Mapping[str, Any]) -> tuple[str | None, int | None, int | None]:
    sizes = photo_obj.get("sizes")
    if isinstance(sizes, list) and sizes:
        best = max(
            (s for s in sizes if isinstance(s, Mapping) and s.get("url")),
            key=lambda s: int(s.get("width") or 0) * int(s.get("height") or 0),
            default=None,
        )
        if best is not None:
            return (
                str(best["url"]),
                int(best["width"]) if best.get("width") else None,
                int(best["height"]) if best.get("height") else None,
            )
    if photo_obj.get("url"):
        return str(photo_obj["url"]), None, None
    return None, None, None


class VkApiConnector(BaseConnector):
    """Incremental VK API v5.199 messages history connector (stdlib urllib)."""

    connector_type = "vk_api"
    platform = "vk"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="ВКонтакте API",
            description=(
                "Инкрементально загружает диалоги и историю сообщений ВКонтакте через токен "
                "доступа (API v5.199) с курсором по каждому диалогу."
            ),
            category="api",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=True,
            fields=(
                ConnectorFieldSpec(
                    key="access_token",
                    label="Токен доступа VK",
                    type="password",
                    secret=True,
                    required=True,
                    placeholder="vk1.a...",
                ),
                ConnectorFieldSpec(
                    key="peer_ids",
                    label="ID диалогов (пусто — все активные)",
                    type="text",
                    required=False,
                    placeholder="123456, 2000000001",
                ),
            ),
        )

    def _vk_call(
        self,
        client: HttpClient,
        token: str,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        url = f"{_VK_API_BASE}/{method}"
        body: dict[str, Any] = {"access_token": token, "v": _VK_API_VERSION}
        if params:
            for k, v in params.items():
                if v is not None:
                    body[str(k)] = v

        for attempt in range(4):
            data = client.post_json(url, form_body=body)
            if not isinstance(data, Mapping):
                raise HttpError(f"VK API ({method}) вернул некорректный ответ.")
            if "error" in data and isinstance(data["error"], Mapping):
                err = data["error"]
                code = int(err.get("error_code") or 0)
                msg = str(err.get("error_msg") or "VK API error")
                if code == 6 and attempt < 3:
                    client.sleep_fn(0.4 * (attempt + 1))
                    continue
                raise HttpError(f"VK API ({method}, код {code}): {msg}")
            return data.get("response")
        raise HttpError(f"VK API ({method}): превышен лимит запросов.")

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        token = _vk_token(secrets)
        if not token:
            return ConnectorTestResult(ok=False, error="Укажите токен доступа ВКонтакте.")
        client = http_client or HttpClient()
        try:
            users = self._vk_call(client, token, "users.get")
            if isinstance(users, list) and users and isinstance(users[0], Mapping):
                u = users[0]
                label = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip() or f"id{u.get('id')}"
                return ConnectorTestResult(
                    ok=True,
                    account_info=f"{label} (id: {u.get('id')})",
                    message=f"Успешное подключение к ВКонтакте: {label}.",
                )
        except Exception as first_exc:
            # Community tokens cannot call users.get without user_ids; fall back to groups.getById.
            try:
                groups_resp = self._vk_call(client, token, "groups.getById")
                groups_list = (
                    groups_resp.get("groups")
                    if isinstance(groups_resp, Mapping)
                    else groups_resp
                )
                if isinstance(groups_list, list) and groups_list and isinstance(groups_list[0], Mapping):
                    g = groups_list[0]
                    label = str(g.get("name") or f"club{g.get('id')}")
                    return ConnectorTestResult(
                        ok=True,
                        account_info=f"Сообщество {label} (id: {g.get('id')})",
                        message=f"Успешное подключение к сообществу ВКонтакте: {label}.",
                    )
            except Exception:
                return ConnectorTestResult(ok=False, error=str(first_exc))
        return ConnectorTestResult(ok=False, error="Не удалось определить профиль ВКонтакте по токену.")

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
        token = _vk_token(secrets)
        if not token:
            return ConnectorSyncResult(status="error", error_message="Токен доступа ВКонтакте не задан.")

        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        peer_cursors: dict[str, int] = {
            str(k): int(v)
            for k, v in (cursor.get("peers") or {}).items()
            if str(v).lstrip("-").isdigit()
        }
        download_media = bool(config.get("download_media", False))
        max_per_peer = max(20, min(5000, int(config.get("max_messages_per_peer") or 500)))
        configured_peers = parse_id_list(config.get("peer_ids"))

        client = http_client or HttpClient()
        names_map: dict[int, str] = {}
        peer_targets: list[tuple[int, str, str]] = []  # (peer_id, title, chat_type)

        try:
            if configured_peers:
                for raw_pid in configured_peers:
                    try:
                        pid = int(raw_pid)
                    except ValueError:
                        continue
                    ctype = "group" if pid >= 2_000_000_000 else "personal"
                    peer_targets.append((pid, f"VK #{pid}", ctype))
            else:
                conv_resp = self._vk_call(
                    client,
                    token,
                    "messages.getConversations",
                    {"count": 50, "extended": 1},
                )
                if isinstance(conv_resp, Mapping):
                    _extract_vk_profiles(conv_resp, names_map)
                    for item in conv_resp.get("items") or []:
                        if not isinstance(item, Mapping):
                            continue
                        conv = item.get("conversation")
                        if not isinstance(conv, Mapping):
                            continue
                        peer_obj = conv.get("peer") if isinstance(conv.get("peer"), Mapping) else {}
                        if peer_obj.get("id") is None:
                            continue
                        pid = int(peer_obj["id"])
                        ptype = str(peer_obj.get("type") or "user").lower()
                        chat_type = "group" if ptype == "chat" else "personal"
                        chat_settings = (
                            conv.get("chat_settings")
                            if isinstance(conv.get("chat_settings"), Mapping)
                            else {}
                        )
                        title = (
                            str(chat_settings.get("title") or "").strip()
                            or names_map.get(pid)
                            or f"VK #{pid}"
                        )
                        peer_targets.append((pid, title, chat_type))
        except Exception as exc:
            return ConnectorSyncResult(status="error", error_message=str(exc))

        if not peer_targets:
            return ConnectorSyncResult(
                status="success",
                new_cursor={"peers": peer_cursors},
                details={"peers_checked": 0},
            )

        parsed_chats: list[ParsedChat] = []
        errors: list[str] = []

        for pid, default_title, chat_type in peer_targets:
            if cancel_event is not None and cancel_event.is_set():
                return ConnectorSyncResult(status="cancelled", new_cursor={"peers": peer_cursors})

            last_seen = int(peer_cursors.get(str(pid), 0))
            collected_raw: list[dict[str, Any]] = []
            max_msg_id = last_seen
            offset = 0

            try:
                while len(collected_raw) < max_per_peer:
                    page_count = min(200, max_per_peer - len(collected_raw))
                    hist = self._vk_call(
                        client,
                        token,
                        "messages.getHistory",
                        {
                            "peer_id": pid,
                            "count": page_count,
                            "offset": offset,
                            "extended": 1,
                        },
                    )
                    if not isinstance(hist, Mapping):
                        break
                    _extract_vk_profiles(hist, names_map)
                    items = hist.get("items") or []
                    if not isinstance(items, list) or not items:
                        break
                    reached_old = False
                    for raw_m in items:
                        if not isinstance(raw_m, Mapping) or raw_m.get("id") is None:
                            continue
                        mid = int(raw_m["id"])
                        if mid <= last_seen:
                            reached_old = True
                            break
                        if mid > max_msg_id:
                            max_msg_id = mid
                        collected_raw.append(dict(raw_m))
                    if reached_old or len(items) < page_count:
                        break
                    offset += len(items)
            except Exception as exc:
                errors.append(f"Диалог {pid}: {exc}")
                continue

            if max_msg_id > last_seen:
                peer_cursors[str(pid)] = max_msg_id

            if not collected_raw:
                continue

            collected_raw.sort(key=lambda item: (int(item.get("date") or 0), int(item.get("id") or 0)))
            title = (
                default_title
                if not default_title.startswith("VK #")
                else (names_map.get(pid) or default_title)
            )
            ext_chat_id = f"vk_api:{pid}"
            media_url_map: dict[str, str] = {}
            participants: list[str] = []
            seen_parts: set[str] = set()
            msgs: list[Message] = []

            for raw_m in collected_raw:
                mid_str = str(raw_m["id"])
                from_id = int(raw_m.get("from_id") or 0)
                if raw_m.get("out") == 1 and from_id not in names_map:
                    author = "Я"
                else:
                    author = names_map.get(from_id) or (f"VK #{from_id}" if from_id else "Собеседник")
                if author and author not in seen_parts and len(seen_parts) < 200:
                    seen_parts.add(author)
                    participants.append(author)

                dt_utc = datetime_from_unix_safe(raw_m.get("date")) or datetime.now(timezone.utc)
                edited_dt = (
                    datetime_from_unix_safe(raw_m.get("update_time"))
                    if raw_m.get("update_time")
                    else None
                )
                text_parts: list[str] = []
                body = str(raw_m.get("text") or "").strip()
                if body:
                    text_parts.append(body)

                reply_to: str | None = None
                rep = raw_m.get("reply_message")
                if isinstance(rep, Mapping) and rep.get("id") is not None:
                    reply_to = str(rep["id"])

                forwarded_from: str | None = None
                fwds = raw_m.get("fwd_messages")
                if isinstance(fwds, list) and fwds and isinstance(fwds[0], Mapping):
                    f_uid = int(fwds[0].get("from_id") or 0)
                    forwarded_from = names_map.get(f_uid) or (f"VK #{f_uid}" if f_uid else "Пересланное")

                media_items: list[MediaItem] = []
                msg_type = MessageType.TEXT
                for att in raw_m.get("attachments") or []:
                    if not isinstance(att, Mapping):
                        continue
                    atype = str(att.get("type") or "").lower()
                    obj = att.get(atype)
                    if not isinstance(obj, Mapping):
                        continue

                    if atype == "photo":
                        purl, w, h = _best_vk_photo_url(obj)
                        fname = f"vk_photo_{obj.get('id', mid_str)}.jpg"
                        src_key: str | None = None
                        if download_media and purl:
                            src_key = f"vk/{pid}/{mid_str}/{fname}"
                            media_url_map[src_key] = purl
                        media_items.append(
                            MediaItem(
                                kind="photo",
                                filename=fname,
                                source_path=src_key,
                                mime_type="image/jpeg",
                                width=w,
                                height=h,
                                missing=src_key is None,
                                missing_reason=None if src_key else "Внешнее вложение VK",
                            )
                        )
                        msg_type = MessageType.MEDIA
                    elif atype == "audio_message":
                        aurl = str(obj.get("link_ogg") or obj.get("link_mp3") or "").strip()
                        fname = f"vk_voice_{obj.get('id', mid_str)}.ogg"
                        src_key = None
                        if download_media and aurl:
                            src_key = f"vk/{pid}/{mid_str}/{fname}"
                            media_url_map[src_key] = aurl
                        media_items.append(
                            MediaItem(
                                kind="voice",
                                filename=fname,
                                source_path=src_key,
                                mime_type="audio/ogg",
                                duration_sec=obj.get("duration"),
                                missing=src_key is None,
                                missing_reason=None if src_key else "Внешнее голосовое VK",
                            )
                        )
                        msg_type = MessageType.MEDIA
                    elif atype == "doc":
                        durl = str(obj.get("url") or "").strip()
                        fname = str(obj.get("title") or f"vk_doc_{obj.get('id', mid_str)}")
                        kind, guessed_mime = classify_media_kind(fname)
                        src_key = None
                        if download_media and durl:
                            src_key = f"vk/{pid}/{mid_str}/{fname}"
                            media_url_map[src_key] = durl
                        media_items.append(
                            MediaItem(
                                kind=kind,
                                filename=fname,
                                source_path=src_key,
                                mime_type=guessed_mime,
                                size_bytes=obj.get("size"),
                                missing=src_key is None,
                                missing_reason=None if src_key else "Внешний документ VK",
                            )
                        )
                        msg_type = MessageType.MEDIA
                    elif atype == "sticker":
                        msg_type = MessageType.STICKER
                        if not text_parts:
                            text_parts.append(f"[Стикер #{obj.get('sticker_id', '')}]")
                    elif atype == "link":
                        lurl = str(obj.get("url") or "").strip()
                        ltitle = str(obj.get("title") or "").strip()
                        if lurl:
                            text_parts.append(f"{ltitle}: {lurl}" if ltitle else lurl)
                    elif atype == "video":
                        vtitle = str(obj.get("title") or "Видео VK").strip()
                        media_items.append(
                            MediaItem(
                                kind="video",
                                filename=vtitle,
                                missing=True,
                                missing_reason="Видео ВКонтакте",
                                duration_sec=obj.get("duration"),
                            )
                        )
                        msg_type = MessageType.MEDIA
                    elif atype == "wall":
                        wtext = str(obj.get("text") or "").strip()
                        if wtext:
                            text_parts.append(f"[Запись на стене] {wtext[:300]}")

                final_text = "\n".join(text_parts).strip()
                if not final_text and not media_items:
                    continue

                msgs.append(
                    Message(
                        source=Source.VK,
                        chat_id=ext_chat_id,
                        msg_id=mid_str,
                        timestamp_utc=dt_utc,
                        author=author,
                        author_id=str(from_id) if from_id else None,
                        text=final_text,
                        entities=extract_url_entities(final_text),
                        type=msg_type,
                        reply_to=reply_to,
                        forwarded_from=forwarded_from,
                        media=media_items,
                        edited=edited_dt,
                    )
                )

            if msgs:
                parsed_chats.append(
                    ParsedChat(
                        chat=ChatInfo(
                            source=Source.VK,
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

        new_cursor = {"peers": peer_cursors}
        if not parsed_chats:
            return ConnectorSyncResult(
                status="error" if errors else "success",
                new_cursor=new_cursor,
                error_message="; ".join(errors[:5]) if errors else None,
                details={"peers_checked": len(peer_targets), "errors": errors[:10]},
            )

        res = import_parsed_chats(
            db,
            media_store,
            parsed_chats,
            source_name="vk",
            input_name=str(connection.get("name") or "VK API"),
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
            details={"peers_checked": len(peer_targets), "errors": errors[:10]},
        )
