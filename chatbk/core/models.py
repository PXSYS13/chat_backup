"""Canonical data models for Чат БК (chatbk)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, BinaryIO, Callable, Iterator


class Source(str, Enum):
    """Built-in messenger and social network export sources."""

    WHATSAPP = "whatsapp"
    TELEGRAM = "telegram"
    VK = "vk"
    DISCORD = "discord"
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"
    VIBER = "viber"
    SIGNAL = "signal"
    TWITTER = "twitter"
    SLACK = "slack"
    OK = "ok"
    GENERIC = "generic"

    def __str__(self) -> str:
        return self.value


class MessageType(str, Enum):
    """Normalized message types across messengers."""

    TEXT = "text"
    MEDIA = "media"
    SYSTEM = "system"
    DELETED = "deleted"
    LOCATION = "location"
    CONTACT = "contact"
    POLL = "poll"
    STICKER = "sticker"
    CALL = "call"

    def __str__(self) -> str:
        return self.value


@dataclass(slots=True)
class TextEntity:
    """Rich text formatting entity with character offset and length in Message.text."""

    type: str
    offset: int
    length: int
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "type": self.type,
            "offset": self.offset,
            "length": self.length,
        }
        if self.extra:
            data["extra"] = dict(self.extra)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TextEntity:
        return cls(
            type=str(data["type"]),
            offset=int(data["offset"]),
            length=int(data["length"]),
            extra=dict(data.get("extra") or {}),
        )


@dataclass(slots=True)
class MediaItem:
    """Attachment metadata associated with a message."""

    kind: str  # photo|video|voice|round_video|audio|document|sticker|contact|other
    filename: str
    source_path: str | None = None
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    missing: bool = False
    missing_reason: str | None = None
    content_hash: str | None = None
    stored_relpath: str | None = None
    size_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "filename": self.filename,
            "source_path": self.source_path,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "duration_sec": self.duration_sec,
            "missing": self.missing,
            "missing_reason": self.missing_reason,
            "content_hash": self.content_hash,
            "stored_relpath": self.stored_relpath,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MediaItem:
        width = data.get("width")
        height = data.get("height")
        duration = data.get("duration_sec")
        size_bytes = data.get("size_bytes")
        return cls(
            kind=str(data.get("kind", "other")),
            filename=str(data.get("filename", "")),
            source_path=data.get("source_path"),
            mime_type=data.get("mime_type"),
            width=int(width) if width is not None else None,
            height=int(height) if height is not None else None,
            duration_sec=float(duration) if duration is not None else None,
            missing=bool(data.get("missing", False)),
            missing_reason=data.get("missing_reason"),
            content_hash=data.get("content_hash"),
            stored_relpath=data.get("stored_relpath"),
            size_bytes=int(size_bytes) if size_bytes is not None else None,
        )


@dataclass(slots=True)
class Reaction:
    """Emoji reaction on a message."""

    emoji: str
    count: int = 1
    authors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "emoji": self.emoji,
            "count": self.count,
            "authors": list(self.authors),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Reaction:
        return cls(
            emoji=str(data["emoji"]),
            count=int(data.get("count", 1)),
            authors=[str(a) for a in (data.get("authors") or [])],
        )


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _coerce_source(source: str | Source) -> str:
    if isinstance(source, Source):
        return source.value
    from chatbk.core.platforms import normalize_platform_slug

    return normalize_platform_slug(str(source))


@dataclass(slots=True)
class Message:
    """Unified chat message normalized across messenger and social network sources."""

    source: str
    chat_id: str
    msg_id: str
    timestamp_utc: datetime
    source_tz: str | None = None
    author: str = ""
    author_id: str | None = None
    text: str = ""
    entities: list[TextEntity] = field(default_factory=list)
    type: MessageType = MessageType.TEXT
    reply_to: str | None = None
    forwarded_from: str | None = None
    media: list[MediaItem] = field(default_factory=list)
    edited: datetime | None = None
    reactions: list[Reaction] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.source = _coerce_source(self.source)
        if not isinstance(self.type, MessageType):
            self.type = MessageType(self.type)
        self.timestamp_utc = _ensure_utc(self.timestamp_utc)
        if self.edited is not None:
            self.edited = _ensure_utc(self.edited)


@dataclass(slots=True)
class ChatInfo:
    """Metadata describing a parsed or synced chat."""

    source: str
    external_id: str
    title: str
    chat_type: str = "personal"
    participants: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.source = _coerce_source(self.source)


@dataclass(slots=True)
class ParseWarning:
    """Non-fatal issue detected while parsing an export."""

    code: str
    message: str
    context: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "context": self.context,
        }


@dataclass(slots=True)
class ParsedChat:
    """Streaming container for one parsed chat and its media opener."""

    chat: ChatInfo
    messages: Iterator[Message]
    media_opener: Callable[[str], BinaryIO | None] | None = None
    warnings: list[ParseWarning] = field(default_factory=list)
