"""Base parser abstractions, session wrapper, shared media/date helpers, and parser registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import unicodedata
from types import TracebackType
from typing import Any, BinaryIO, Callable, Iterator
import zipfile

from chatbk.core.models import ParsedChat, TextEntity

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")

_PHOTO_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".heic", ".heif", ".tif", ".tiff", ".avif",
})
_VIDEO_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp",
})
_VOICE_EXTS = frozenset({".opus", ".ogg", ".oga", ".amr"})
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".flac", ".wma", ".m4a", ".aac"})
_DOC_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv",
    ".rtf", ".odt", ".ods", ".zip", ".rar", ".7z", ".tar", ".gz", ".apk", ".epub",
})

_EXTRA_MIME_MAP: dict[str, str] = {
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".avif": "image/avif",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".amr": "audio/amr",
    ".m4a": "audio/mp4",
    ".tgs": "application/x-tgsticker",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".vcf": "text/vcard",
}

_SOURCE_ALIASES: dict[str, str] = {
    "x": "twitter",
    "x.com": "twitter",
    "vkontakte": "vk",
    "messenger": "facebook",
    "fb": "facebook",
    "ig": "instagram",
    "tg": "telegram",
    "wa": "whatsapp",
    "dc": "discord",
    "odnoklassniki": "ok",
    "ok.ru": "ok",
    "csv": "generic",
    "json": "generic",
}

_COMMON_DT_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y, %H:%M:%S",
    "%d.%m.%Y, %H:%M",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y, %H:%M:%S",
    "%d/%m/%Y, %H:%M",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y, %H:%M:%S",
    "%m/%d/%Y, %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%d/%m/%Y",
)

_TZ_STR_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Shared pure-stdlib parser helpers
# ---------------------------------------------------------------------------


def safe_fs_path(path: Path) -> Path:
    """Return a filesystem path safe for Windows long paths (>= 240 chars)."""
    p = Path(path)
    if os.name != "nt":
        return p
    raw = os.fspath(p)
    if raw.startswith("\\\\?\\"):
        return p
    resolved = os.path.abspath(raw)
    if len(resolved) >= 240:
        if resolved.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + resolved[2:])
        return Path("\\\\?\\" + resolved)
    return p


def is_junk_zip_entry(name: str) -> bool:
    """Return True for macOS metadata entries or directory markers inside a ZIP."""
    norm = name.replace("\\", "/")
    if norm.endswith("/"):
        return True
    parts = norm.split("/")
    return any(p == "__MACOSX" or p.startswith("._") for p in parts)


def _score_decoded_name(text: str) -> int:
    """Heuristic score preferring real Cyrillic/Latin text over CP866 box-drawing mojibake."""
    score = 0
    for ch in text:
        cp = ord(ch)
        if 0x0400 <= cp <= 0x04FF:  # Cyrillic
            score += 4
        elif 0x2500 <= cp <= 0x259F:  # Box drawing / block elements (CP1251 read as CP866!)
            score -= 8
        elif 0x0020 <= cp <= 0x007E:  # ASCII printable
            score += 1
        elif cp == 0xFFFD:
            score -= 10
    return score


def decode_zip_name_variants(info: zipfile.ZipInfo) -> list[str]:
    """Return candidate decoded paths for a ZipInfo entry (handling non-UTF8 Cyrillic zips).

    Ordered best-first so CP1251 vs CP866 Russian archives decode accurately AND every
    plausible variant is available for media filename lookups.
    """
    raw_name = info.filename
    if info.flag_bits & 0x800:
        nfc = unicodedata.normalize("NFC", raw_name)
        return [raw_name] if nfc == raw_name else [nfc, raw_name]

    try:
        raw_bytes = raw_name.encode("cp437")
    except UnicodeEncodeError:
        nfc = unicodedata.normalize("NFC", raw_name)
        return [raw_name] if nfc == raw_name else [nfc, raw_name]

    # If valid UTF-8 bytes were stored without flag_bits 0x800, UTF-8 is authoritative.
    utf8_decoded: str | None = None
    try:
        utf8_decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        utf8_decoded = None

    candidates: list[str] = []
    if utf8_decoded is not None:
        candidates.append(utf8_decoded)

    legacy: list[tuple[int, str]] = []
    for enc in ("cp866", "cp1251"):
        try:
            dec = raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
        if dec not in candidates:
            legacy.append((_score_decoded_name(dec), dec))
    legacy.sort(key=lambda pair: pair[0], reverse=True)
    for _, dec in legacy:
        if dec not in candidates:
            candidates.append(dec)

    if raw_name not in candidates:
        candidates.append(raw_name)

    out: list[str] = []
    for c in candidates:
        if c not in out:
            out.append(c)
        nfc = unicodedata.normalize("NFC", c)
        if nfc not in out:
            out.append(nfc)
    return out


def normalize_rel_path(raw_path: str) -> str | None:
    """Normalize a relative export media path to POSIX form, rejecting traversal."""
    cleaned = str(raw_path or "").strip().replace("\\", "/")
    cleaned = cleaned.split("?", 1)[0].split("#", 1)[0]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ("..", "") for part in parts):
        return None
    if ":" in parts[0]:
        return None
    return "/".join(parts)


def norm_lookup_key(rel_path: str) -> str:
    """Casefolded NFC lookup key for cross-platform macOS/Windows filename matching."""
    return unicodedata.normalize("NFC", rel_path).strip().casefold()


def extract_url_entities(text: str) -> list[TextEntity]:
    """Extract URL TextEntity items with exact Python str character offsets."""
    if not text:
        return []
    entities: list[TextEntity] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0).rstrip(".,);!?")
        if not url:
            continue
        entities.append(
            TextEntity(
                type="link",
                offset=m.start(),
                length=len(url),
                extra={"href": url},
            )
        )
    return entities


def guess_mime_type(filename: str, explicit_mime: str | None = None) -> str | None:
    if explicit_mime and isinstance(explicit_mime, str) and explicit_mime.strip():
        return explicit_mime.strip()
    if not filename:
        return None
    ext = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    if ext in _EXTRA_MIME_MAP:
        return _EXTRA_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed


def classify_media_kind(filename: str, explicit_mime: str | None = None) -> tuple[str, str | None]:
    """Classify a filename / MIME type into canonical MediaItem.kind and resolved MIME."""
    mime = guess_mime_type(filename, explicit_mime)
    ext = PurePosixPath(filename.replace("\\", "/")).suffix.lower() if filename else ""
    upper = PurePosixPath(filename.replace("\\", "/")).name.upper() if filename else ""

    if ext == ".vcf" or (mime and "vcard" in mime.lower()):
        return "contact", mime or "text/vcard"
    if ext in (".webp", ".tgs") or (mime and "tgsticker" in mime.lower()):
        return "sticker", mime or "image/webp"
    if ext in _PHOTO_EXTS or (mime and mime.lower().startswith("image/")):
        return "photo", mime
    if ext in _VIDEO_EXTS or (mime and mime.lower().startswith("video/")):
        return "video", mime
    if ext in _VOICE_EXTS:
        return "voice", mime
    if ext in _AUDIO_EXTS or (mime and mime.lower().startswith("audio/")):
        if upper.startswith(("PTT-", "VOICE-", "AUDIO-")) or "-AUDIO-" in upper:
            return "voice", mime
        return "audio", mime
    if ext in _DOC_EXTS:
        return "document", mime
    return "document", mime


def parse_tz_offset_minutes(options: dict[str, Any] | None) -> int | None:
    """Extract optional timezone offset in minutes from parser options."""
    if not options:
        return None
    raw_min = options.get("tz_offset_minutes")
    if raw_min is not None and raw_min != "" and not isinstance(raw_min, bool):
        try:
            val = int(raw_min)
            if -720 <= val <= 840:
                return val
        except (TypeError, ValueError):
            pass
    raw_str = options.get("tz_offset")
    if isinstance(raw_str, str) and raw_str.strip():
        m = _TZ_STR_RE.match(raw_str.strip())
        if m:
            sign = 1 if m.group(1) == "+" else -1
            hh = int(m.group(2))
            mm = int(m.group(3) or "0")
            total = sign * (hh * 60 + mm)
            if -720 <= total <= 840:
                return total
    return None


def format_utc_offset(offset_minutes: int) -> str:
    """Format an integer minute offset as ``UTC+HH:MM`` / ``UTC-HH:MM``."""
    sign = "+" if offset_minutes >= 0 else "-"
    abs_min = abs(int(offset_minutes))
    hh, mm = divmod(abs_min, 60)
    return f"UTC{sign}{hh:02d}:{mm:02d}"


def format_iso_tz_offset(delta: timedelta) -> str | None:
    total_sec = round(delta.total_seconds())
    if abs(total_sec) > 14 * 3600:
        return None
    offset_min = round(total_sec / 60)
    sign = "+" if offset_min >= 0 else "-"
    abs_min = abs(offset_min)
    hh, mm = divmod(abs_min, 60)
    return f"{sign}{hh:02d}:{mm:02d}"


def datetime_from_unix_safe(ts: int | float) -> datetime | None:
    """Convert Unix timestamp (seconds or milliseconds) to UTC datetime safely on Windows."""
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if abs(val) > 1e11:  # milliseconds
        val = val / 1000.0
    if val < -62135596800 or val > 253402300799:
        return None
    try:
        return _EPOCH_UTC + timedelta(seconds=val)
    except (OverflowError, ValueError):
        return None


def parse_flexible_datetime(
    raw: Any,
    *,
    tz_offset_minutes: int | None = None,
    date_format: str | None = None,
) -> tuple[datetime | None, str | None]:
    """Parse timestamps from Unix epoch (s/ms), ISO-8601, or common date/time strings."""
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        dt = datetime_from_unix_safe(raw)
        return dt, None

    text = str(raw).strip()
    if not text:
        return None, None

    # Pure numeric timestamp string (seconds or milliseconds)
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        dt = datetime_from_unix_safe(float(text))
        if dt is not None:
            return dt, None

    # Explicit custom format if supplied
    if date_format:
        try:
            dt_fmt = datetime.strptime(text, date_format)
            if dt_fmt.tzinfo is not None:
                off = dt_fmt.utcoffset()
                src_tz = format_iso_tz_offset(off) if off is not None else None
                return dt_fmt.astimezone(timezone.utc), src_tz
            if tz_offset_minutes is not None:
                tz = timezone(timedelta(minutes=tz_offset_minutes))
                return dt_fmt.replace(tzinfo=tz).astimezone(timezone.utc), format_utc_offset(tz_offset_minutes)
            return dt_fmt.replace(tzinfo=timezone.utc), None
        except ValueError:
            pass

    # ISO-8601 (handles 'Z', '+03:00', fractional seconds, space separator)
    iso_cand = text
    if iso_cand.endswith(("Z", "z")):
        iso_cand = iso_cand[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", iso_cand):
        iso_cand = iso_cand[:-2] + ":" + iso_cand[-2:]
    try:
        dt_iso = datetime.fromisoformat(iso_cand)
        if dt_iso.tzinfo is not None:
            off = dt_iso.utcoffset()
            src_tz = format_iso_tz_offset(off) if off is not None else None
            return dt_iso.astimezone(timezone.utc), src_tz
        if tz_offset_minutes is not None:
            tz = timezone(timedelta(minutes=tz_offset_minutes))
            return dt_iso.replace(tzinfo=tz).astimezone(timezone.utc), format_utc_offset(tz_offset_minutes)
        return dt_iso.replace(tzinfo=timezone.utc), None
    except ValueError:
        pass

    # Strip trailing UTC/GMT label if present
    cleaned = re.sub(r"\s+(?:UTC|GMT)$", "", text, flags=re.IGNORECASE).strip()
    for fmt in _COMMON_DT_FORMATS:
        try:
            dt_p = datetime.strptime(cleaned, fmt)
            if tz_offset_minutes is not None:
                tz = timezone(timedelta(minutes=tz_offset_minutes))
                return dt_p.replace(tzinfo=tz).astimezone(timezone.utc), format_utc_offset(tz_offset_minutes)
            return dt_p.replace(tzinfo=timezone.utc), None
        except ValueError:
            continue

    return None, None


class DirMediaResolver:
    """Safe, NFC/NFD-tolerant directory media resolver & opener."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root).resolve()
        self._by_rel: dict[str, tuple[str, Path]] | None = None
        self._by_base: dict[str, tuple[str, Path]] | None = None

    def _ensure_index(self) -> None:
        if self._by_rel is not None:
            return
        by_rel: dict[str, tuple[str, Path]] = {}
        by_base: dict[str, tuple[str, Path]] = {}
        safe_root = safe_fs_path(self._root)
        if safe_root.is_dir():
            for dirpath, dirs, files in os.walk(os.fspath(safe_root)):
                dirs[:] = [d for d in dirs if d != "__MACOSX"]
                for fname in files:
                    if fname.startswith("._"):
                        continue
                    full = Path(dirpath) / fname
                    try:
                        rel = full.relative_to(safe_root).as_posix()
                    except ValueError:
                        try:
                            rel = full.relative_to(self._root).as_posix()
                        except ValueError:
                            continue
                    by_rel.setdefault(norm_lookup_key(rel), (rel, full))
                    by_base.setdefault(norm_lookup_key(fname), (rel, full))
        self._by_rel = by_rel
        self._by_base = by_base

    def resolve(self, raw_rel_path: str, *, fallback_basename: bool = True) -> tuple[bool, str | None, int | None]:
        norm = normalize_rel_path(raw_rel_path)
        if norm is None:
            return False, None, None
        direct = self._root.joinpath(*norm.split("/"))
        try:
            direct.resolve().relative_to(self._root)
        except ValueError:
            return False, None, None
        safe_direct = safe_fs_path(direct)
        if safe_direct.is_file():
            try:
                return True, norm, safe_direct.stat().st_size
            except OSError:
                return True, norm, None
        self._ensure_index()
        assert self._by_rel is not None and self._by_base is not None
        hit = self._by_rel.get(norm_lookup_key(norm))
        if hit is None and fallback_basename:
            base = norm.rsplit("/", 1)[-1]
            hit = self._by_base.get(norm_lookup_key(base))
        if hit is not None:
            rel, full = hit
            sf = safe_fs_path(full)
            if sf.is_file():
                try:
                    return True, rel, sf.stat().st_size
                except OSError:
                    return True, rel, None
        return False, norm, None

    def open(self, rel_path: str) -> BinaryIO | None:
        norm = normalize_rel_path(rel_path)
        if norm is None:
            return None
        direct = self._root.joinpath(*norm.split("/"))
        try:
            direct.resolve().relative_to(self._root)
        except ValueError:
            return None
        safe_direct = safe_fs_path(direct)
        if safe_direct.is_file():
            try:
                return open(safe_direct, "rb")
            except OSError:
                return None
        self._ensure_index()
        assert self._by_rel is not None and self._by_base is not None
        hit = self._by_rel.get(norm_lookup_key(norm))
        if hit is None:
            hit = self._by_base.get(norm_lookup_key(norm.rsplit("/", 1)[-1]))
        if hit is not None:
            try:
                return open(safe_fs_path(hit[1]), "rb")
            except OSError:
                return None
        return None


class ZipMediaResolver:
    """Safe, multi-encoding & NFC/NFD-tolerant ZIP media resolver & opener."""

    def __init__(self, zf: zipfile.ZipFile, base_prefixes: list[str] | str = "") -> None:
        self._zf = zf
        self._exact: dict[str, tuple[str, zipfile.ZipInfo]] = {}
        self._norm: dict[str, tuple[str, zipfile.ZipInfo]] = {}
        self._by_base: dict[str, tuple[str, zipfile.ZipInfo]] = {}

        raw_prefixes = [base_prefixes] if isinstance(base_prefixes, str) else list(base_prefixes)
        prefix_slashes: list[str] = []
        for p in raw_prefixes:
            cleaned = p.strip("/")
            slash = f"{cleaned}/" if cleaned else ""
            if slash not in prefix_slashes:
                prefix_slashes.append(slash)
        if not prefix_slashes:
            prefix_slashes = [""]

        for info in zf.infolist():
            if info.is_dir():
                continue
            variants = decode_zip_name_variants(info)
            if any(is_junk_zip_entry(v) for v in variants):
                continue
            for candidate in variants:
                posix = candidate.replace("\\", "/").lstrip("/")
                for prefix_slash in prefix_slashes:
                    if prefix_slash:
                        if not posix.startswith(prefix_slash):
                            continue
                        rel = posix[len(prefix_slash) :]
                    else:
                        rel = posix
                    norm_rel = normalize_rel_path(rel)
                    if norm_rel is None:
                        continue
                    self._exact.setdefault(norm_rel, (norm_rel, info))
                    self._norm.setdefault(norm_lookup_key(norm_rel), (norm_rel, info))
                    base = norm_rel.rsplit("/", 1)[-1]
                    self._by_base.setdefault(norm_lookup_key(base), (norm_rel, info))

    def _lookup(self, raw_rel_path: str, *, fallback_basename: bool = True) -> tuple[str, zipfile.ZipInfo] | None:
        norm = normalize_rel_path(raw_rel_path)
        if norm is None:
            return None
        hit = self._exact.get(norm)
        if hit is not None:
            return hit
        hit = self._norm.get(norm_lookup_key(norm))
        if hit is not None:
            return hit
        if fallback_basename:
            return self._by_base.get(norm_lookup_key(norm.rsplit("/", 1)[-1]))
        return None

    def resolve(self, raw_rel_path: str, *, fallback_basename: bool = True) -> tuple[bool, str | None, int | None]:
        norm = normalize_rel_path(raw_rel_path)
        if norm is None:
            return False, None, None
        hit = self._lookup(norm, fallback_basename=fallback_basename)
        if hit is not None:
            canonical_rel, info = hit
            return True, canonical_rel, info.file_size
        return False, norm, None

    def open(self, rel_path: str) -> BinaryIO | None:
        hit = self._lookup(rel_path)
        if hit is None:
            return None
        _, info = hit
        try:
            return self._zf.open(info, "r")
        except (KeyError, OSError, RuntimeError, zipfile.BadZipFile):
            return None


# ---------------------------------------------------------------------------
# Core parser abstractions & registry
# ---------------------------------------------------------------------------


class ExportFormatError(ValueError):
    """User-facing error raised when an input does not match an expected export format."""

    def __init__(
        self,
        user_message: str,
        source_hint: str | None = None,
        guide_key: str | None = None,
    ) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.source_hint = source_hint
        self.guide_key = guide_key


class ParseSession:
    """Context manager wrapping a streaming iterator of ParsedChat objects and cleanup hook."""

    def __init__(
        self,
        chats: Iterator[ParsedChat],
        close_cb: Callable[[], None] | None = None,
    ) -> None:
        self._chats = chats
        self._close_cb = close_cb
        self._closed = False

    def __enter__(self) -> ParseSession:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        self.close()
        return False

    def __iter__(self) -> Iterator[ParsedChat]:
        return self._chats

    def __next__(self) -> ParsedChat:
        return next(self._chats)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._close_cb is not None:
                self._close_cb()


class BaseParser(ABC):
    """Abstract base class for messenger & social-network export parsers."""

    name: str = ""
    display_name: str = ""
    priority: int = 50

    @abstractmethod
    def can_parse(self, path: Path) -> bool:
        """Return True if this parser recognizes the given file or directory."""

    def can_parse_with_options(self, path: Path, options: dict[str, Any] | None = None) -> bool:
        """Optional hook allowing detection to account for explicit import options."""
        return self.can_parse(path)

    @abstractmethod
    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
    ) -> ParseSession:
        """Open and return a streaming ParseSession for the export at path."""


class ParserRegistry:
    """Priority-ordered registry of available messenger & social export parsers."""

    def __init__(self) -> None:
        self._parsers: dict[str, BaseParser] = {}
        self._order: dict[str, int] = {}
        self._counter: int = 0

    def register(self, parser: BaseParser) -> None:
        if not parser.name:
            raise ValueError("Parser must define a non-empty 'name'.")
        key = parser.name.strip().lower()
        if key not in self._order:
            self._order[key] = self._counter
            self._counter += 1
        self._parsers[key] = parser

    def get(self, name: str) -> BaseParser | None:
        if not name:
            return None
        key = name.strip().lower()
        hit = self._parsers.get(key)
        if hit is not None:
            return hit
        alias = _SOURCE_ALIASES.get(key)
        if alias:
            return self._parsers.get(alias)
        if key.startswith("custom:"):
            return self._parsers.get("generic")
        return None

    def get_by_source(self, source: str) -> BaseParser | None:
        """Look up parser by canonical platform slug or common alias."""
        return self.get(source)

    def _sorted_parsers(self) -> list[BaseParser]:
        return [
            parser
            for _, parser in sorted(
                self._parsers.items(),
                key=lambda kv: (getattr(kv[1], "priority", 50), self._order.get(kv[0], 0)),
            )
        ]

    def all(self) -> list[BaseParser]:
        return self._sorted_parsers()

    def list_parsers(self) -> list[BaseParser]:
        """Return all registered parsers sorted by detection priority."""
        return self._sorted_parsers()

    def detect(
        self,
        path: Path,
        options: dict[str, Any] | None = None,
    ) -> BaseParser | None:
        target = Path(path)
        for parser in self._sorted_parsers():
            try:
                if options is not None and hasattr(parser, "can_parse_with_options"):
                    matched = parser.can_parse_with_options(target, options)
                else:
                    matched = parser.can_parse(target)
                if matched:
                    return parser
            except OSError:
                continue
        return None


def build_default_registry() -> ParserRegistry:
    """Build the default parser registry with all supported platform parsers."""
    registry = ParserRegistry()

    specs: tuple[tuple[str, str], ...] = (
        ("chatbk.parsers.telegram", "TelegramParser"),
        ("chatbk.parsers.vk", "VKParser"),
        ("chatbk.parsers.discord", "DiscordParser"),
        ("chatbk.parsers.meta", "InstagramParser"),
        ("chatbk.parsers.meta", "FacebookParser"),
        ("chatbk.parsers.viber", "ViberParser"),
        ("chatbk.parsers.signal", "SignalParser"),
        ("chatbk.parsers.twitter", "TwitterParser"),
        ("chatbk.parsers.slack", "SlackParser"),
        ("chatbk.parsers.ok_ru", "OKParser"),
        ("chatbk.parsers.whatsapp", "WhatsAppParser"),
        ("chatbk.parsers.generic", "GenericParser"),
    )

    for module_name, class_name in specs:
        try:
            mod = __import__(module_name, fromlist=[class_name])
            cls = getattr(mod, class_name)
            registry.register(cls())
        except ImportError:
            pass

    return registry


def get_default_registry() -> ParserRegistry:
    """Backward-compatible alias for ``build_default_registry()``."""
    return build_default_registry()
