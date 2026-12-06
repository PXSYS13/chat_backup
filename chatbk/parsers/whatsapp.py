"""WhatsApp chat export parser (Android & iOS; RU & EN; .zip, directory, .txt)."""

from __future__ import annotations

import hashlib
import io
import mimetypes
import os
import re
import unicodedata
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, TextIO

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    ParseWarning,
    Source,
    TextEntity,
)
from chatbk.parsers.base import (
    BaseParser,
    ExportFormatError,
    ParseSession,
    decode_zip_name_variants,
    format_utc_offset,
    parse_tz_offset_minutes,
)

# Invisible formatting/bidi characters & BOM that WhatsApp injects around timestamps/attachments.
# Note: U+200D (ZWJ) is deliberately preserved so compound emojis remain intact.
_INVISIBLE_RE = re.compile(r"[\ufeff\u061c\u200b\u200c\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069]")
_NBSP_RE = re.compile(r"[\u00a0\u202f\u2007]")

# Map Arabic-Indic, Extended Arabic-Indic (Persian), Devanagari, and Fullwidth digits to ASCII 0-9.
_UNICODE_DIGITS_TRANS = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩"
    "۰۱۲۳۴۵۶۷۸۹"
    "०१२३४५६७८९"
    "０１２３４５６７８９",
    "0123456789" * 4,
)

_PREFIX_AMPM = r"(?:(오전|오후|上午|下午|午前|午後)\s*)?"
_SUFFIX_AMPM = r"(?:\s*([AaPp]\.?\s*[Mm]\.?|д\.?\s*п\.?|п\.?\s*п\.?|[صم]))?"

_IOS_HEADER_RE = re.compile(
    r"^\[(\d{1,4})([./-])\s*(\d{1,2})\2\s*(\d{1,4})\.?(?:[,،]\s*|\s+)"
    + _PREFIX_AMPM
    + r"(\d{1,2})([:.])(\d{2})(?:\7(\d{2}))?"
    + _SUFFIX_AMPM
    + r"\]\s*(.*)$"
)
_ANDROID_HEADER_RE = re.compile(
    r"^(\d{1,4})([./-])\s*(\d{1,2})\2\s*(\d{1,4})\.?(?:[,،]\s*|\s+)"
    + _PREFIX_AMPM
    + r"(\d{1,2})([:.])(\d{2})(?:\7(\d{2}))?"
    + _SUFFIX_AMPM
    + r"\s+[-–]\s+(.*)$"
)

_AUTHOR_SPLIT_RE = re.compile(r"^([^:\n]{1,120}):(?: (.*)|$)$")

# Attachments (RU, EN, UK, DE, ES, FR, TR)
_IOS_ATTACH_RE = re.compile(
    r"<\s*(?:прикреплено|attached|додано|angehängt|adjunto|pièce\s+jointe|eklendi)\s*:\s*([^<>\r\n]+?)\s*>",
    re.IGNORECASE,
)
_ANDROID_ATTACH_RE = re.compile(
    r"^\s*(.+?)\s*\((?:файл приложен|файл добавлен|файл прикрепл[её]н|file attached|файл додано|datei angehängt|archivo adjunto|fichier joint|dosya eklendi)\)\s*$",
    re.IGNORECASE,
)

# Edited marker (WhatsApp appends this marker without an edit timestamp; RU, EN, UK, KK, DE, ES, FR, TR)
_EDITED_MARKER_RE = re.compile(
    r"(?:\s*<(?:"
    r"Сообщение изменено|This message was edited|Це повідомлення змінено|"
    r"Бұл хабарлама өңделді|Diese Nachricht wurde bearbeitet|"
    r"Se editó este mensaje|Ce message a été modifié|Bu mesaj düzenlendi"
    r")>\s*)$",
    re.IGNORECASE,
)

# View Once photo/video markers
_VIEW_ONCE_MAP: dict[str, str] = {
    "посмотреть один раз": "other",
    "<посмотреть один раз>": "other",
    "одноразовое фото": "photo",
    "одноразовое видео": "video",
    "вы получили одноразовое фото": "photo",
    "вы получили одноразовое видео": "video",
    "view once": "other",
    "<view once>": "other",
    "view once photo": "photo",
    "view once video": "video",
    "you received a view once photo": "photo",
    "you received a view once video": "video",
    "einmalansicht": "other",
    "ver una vez": "other",
    "vue unique": "other",
    "bir kez görüntüle": "other",
}

# Omitted media exact line markers -> MediaItem.kind (RU, EN, UK, KK, DE, ES, FR, TR)
_OMITTED_MEDIA_MAP: dict[str, str] = {
    "<медиа отсутствуют>": "other",
    "<медиафайл отсутствует>": "other",
    "<медиафайлы отсутствуют>": "other",
    "медиа отсутствуют": "other",
    "<media omitted>": "other",
    "media omitted": "other",
    "<медіафайли відсутні>": "other",
    "медіафайли відсутні": "other",
    "<медиафайл жоқ>": "other",
    "<medien ausgeschlossen>": "other",
    "medien ausgeschlossen": "other",
    "<multimedia omitido>": "other",
    "multimedia omitido": "other",
    "<médias omis>": "other",
    "médias omis": "other",
    "<medya dahil edilmedi>": "other",
    "medya dahil edilmedi": "other",
    "изображение отсутствует": "photo",
    "<изображение отсутствует>": "photo",
    "фото отсутствует": "photo",
    "<фото отсутствует>": "photo",
    "зображення відсутнє": "photo",
    "image omitted": "photo",
    "<image omitted>": "photo",
    "bild weggelassen": "photo",
    "imagen omitida": "photo",
    "image omise": "photo",
    "видео отсутствует": "video",
    "<видео отсутствует>": "video",
    "відео відсутнє": "video",
    "video omitted": "video",
    "<video omitted>": "video",
    "video weggelassen": "video",
    "video omitido": "video",
    "vidéo omise": "video",
    "аудио отсутствует": "voice",
    "<аудио отсутствует>": "voice",
    "голосовое сообщение отсутствует": "voice",
    "аудіо відсутнє": "voice",
    "audio omitted": "voice",
    "<audio omitted>": "voice",
    "audio weggelassen": "voice",
    "audio omitido": "voice",
    "audio omis": "voice",
    "стикер отсутствует": "sticker",
    "<стикер отсутствует>": "sticker",
    "стікер відсутній": "sticker",
    "sticker omitted": "sticker",
    "<sticker omitted>": "sticker",
    "sticker weggelassen": "sticker",
    "gif отсутствует": "video",
    "<gif отсутствует>": "video",
    "gif omitted": "video",
    "<gif omitted>": "video",
    "документ отсутствует": "document",
    "<документ отсутствует>": "document",
    "документ відсутній": "document",
    "document omitted": "document",
    "<document omitted>": "document",
    "dokument weggelassen": "document",
    "documento omitido": "document",
    "document omis": "document",
    "карточка контакта отсутствует": "contact",
    "контакт отсутствует": "contact",
    "contact card omitted": "contact",
    "<contact card omitted>": "contact",
}

_DELETED_MARKERS: set[str] = {
    "данное сообщение удалено",
    "данное сообщение удалено.",
    "вы удалили данное сообщение",
    "вы удалили данное сообщение.",
    "это сообщение удалено",
    "это сообщение удалено.",
    "это сообщение было удалено",
    "это сообщение было удалено.",
    "сообщение удалено",
    "this message was deleted",
    "this message was deleted.",
    "you deleted this message",
    "you deleted this message.",
    # Ukrainian
    "це повідомлення видалено",
    "це повідомлення видалено.",
    "це повідомлення було видалено",
    "це повідомлення було видалено.",
    "ви видалили це повідомлення",
    "ви видалили це повідомлення.",
    # Kazakh
    "бұл хабарлама жойылды",
    "бұл хабарлама жойылды.",
    "сіз бұл хабарламаны жойдыңыз",
    "сіз бұл хабарламаны жойдыңыз.",
    # German
    "diese nachricht wurde gelöscht",
    "diese nachricht wurde gelöscht.",
    "du hast diese nachricht gelöscht",
    "du hast diese nachricht gelöscht.",
    # Spanish
    "se eliminó este mensaje",
    "se eliminó este mensaje.",
    "eliminaste este mensaje",
    "eliminaste este mensaje.",
    "este mensaje fue eliminado",
    "este mensaje fue eliminado.",
    # French
    "ce message a été supprimé",
    "ce message a été supprimé.",
    "vous avez supprimé ce message",
    "vous avez supprimé ce message.",
    # Turkish
    "bu mesaj silindi",
    "bu mesaj silindi.",
    "bu mesajı sildiniz",
    "bu mesajı sildiniz.",
}

# System messages (banners, group/community actions, missed calls; RU, EN, UK, KK, DE, ES, FR, TR)
_ENCRYPTION_PATTERNS = (
    re.compile(r"сообщения и звонки защищены сквозным шифрованием", re.IGNORECASE),
    re.compile(r"сообщения в этом чате защищены сквозным шифрованием", re.IGNORECASE),
    re.compile(r"messages and calls are end-to-end encrypted", re.IGNORECASE),
    re.compile(r"messages to this (?:chat|group|community) (?:and calls )?are now secured with end-to-end encryption", re.IGNORECASE),
    re.compile(r"этот чат вед[её]тся с бизнес-аккаунтом", re.IGNORECASE),
    re.compile(r"this chat is with a business account", re.IGNORECASE),
    re.compile(r"ваш код безопасности с .+ изменился", re.IGNORECASE),
    re.compile(r"your security code with .+ changed", re.IGNORECASE),
    re.compile(r"повідомлення та дзвінки захищено наскрізним шифруванням", re.IGNORECASE),
    re.compile(r"хабарламалар мен қоңыраулар өтпелі шифрлаумен қорғалған", re.IGNORECASE),
    re.compile(r"nachrichten und anrufe sind ende-zu-ende-verschlüsselt", re.IGNORECASE),
    re.compile(r"los mensajes y las llamadas están cifrados de extremo a extremo", re.IGNORECASE),
    re.compile(r"les messages et les appels sont chiffrés de bout en bout", re.IGNORECASE),
    re.compile(r"mesajlar ve aramalar uçtan uca şifrelidir", re.IGNORECASE),
)

_GROUP_SYSTEM_PATTERNS = (
    re.compile(r"(?:создал(?:\(а\)|а)? (?:группу|сообщество)|created (?:group|this community)|створив(?:\(ла\))? групу)", re.IGNORECASE),
    re.compile(r"(?:добавил(?:\(а\)|а)? |added |додав(?:\(ла\))? |hat .+ hinzugefügt|añadió a |a ajouté |kişisini ekledi)", re.IGNORECASE),
    re.compile(r"(?:удалил(?:\(а\)|а)? (?!данное сообщение|это сообщение)|removed |видалив(?:\(ла\))? |hat .+ entfernt|eliminó a |a retiré )", re.IGNORECASE),
    re.compile(r"(?:вышел|вышла|покинул(?:\(а\)|а)? (?:группу|сообщество)|\bleft$|вийшов|вийшла|hat die gruppe verlassen|salió del grupo|a quitté|gruptan ayrıldı)", re.IGNORECASE),
    re.compile(
        r"(?:изменил(?:\(а\)|а)? (?:тему|название|значок|иконку|описание|настройки) (?:группы|сообщества)|"
        r"changed the (?:subject|group name|group description|group settings|community)|"
        r"changed this group's icon|змінив(?:\(ла\))? (?:тему|назву|опис) групи|"
        r"hat den gruppennamen|cambió el asunto|a modifié le sujet|grup konusunu değiştirdi)",
        re.IGNORECASE,
    ),
    re.compile(r"(?:присоединил(?:ся|ась)|joined using|приєднався|приєдналася|trat über den einladungslink|se unió mediante|a rejoint via|davet bağlantısıyla katıldı)", re.IGNORECASE),
    re.compile(r"(?:теперь администратор|назначил(?:\(а\)|а)? администратором|now an admin|тепер адміністратор|ist jetzt admin|ahora es admin|est maintenant admin)", re.IGNORECASE),
    re.compile(r"(?:исчезающие сообщения|disappearing messages|зникаючі повідомлення|selbstlöschende nachrichten|mensajes temporales|messages éphémères|süreli mesajlar|жоғалатын хабарламалар)", re.IGNORECASE),
)

_MISSED_CALL_RE = re.compile(
    r"^(?:пропущенный (?:групповой )?(?:голосовой звонок|видеозвонок)|"
    r"missed (?:group )?(?:voice|video) call|"
    r"(?:голосовой звонок|видеозвонок|voice call|video call)|"
    r"пропущений (?:голосовий дзвінок|відеодзвінок)|"
    r"verpasster (?:sprach|video)anruf|"
    r"(?:llamada|videollamada) perdida|"
    r"appel (?:vocal|vidéo) manqué|"
    r"cevapsız (?:sesli|görüntülü) arama|"
    r"қабылданбаған (?:дыбыстық|бейне) қоңырау)\.?$",
    re.IGNORECASE,
)

# Location detection
_LOCATION_LINE_RE = re.compile(
    r"^(?:(?:местоположение|геопозиция|location)\s*:\s*)?"
    r"(https?://(?:maps\.google\.com|www\.google\.com/maps|goo\.gl/maps|maps\.app\.goo\.gl)\S*)\s*$",
    re.IGNORECASE,
)
_LIVE_LOCATION_RE = re.compile(
    r"^(?:текущая геопозиция передана|трансляция геопозиции|live location shared)\.?$",
    re.IGNORECASE,
)
_COORDS_RE = re.compile(r"[?&@](?:q=|ll=)?(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)")

# Poll detection
_POLL_HEADER_RE = re.compile(r"^(?:ОПРОС|POLL)\s*:\s*(.*)$", re.IGNORECASE)
_POLL_OPTION_RE = re.compile(
    r"^(?:ВАРИАНТ|OPTION)\s*:\s*(.+?)(?:\s*\((\d+)\s*(?:голос(?:а|ов)?|votes?)?\))?\s*$",
    re.IGNORECASE,
)

# URLs for TextEntity extraction
_URL_RE = re.compile(r"https?://[^\s<>\"']+")

# Chat title cleanup prefixes
_CHAT_TITLE_PREFIXES = (
    re.compile(r"^чат\s+whatsapp\s+с\s+", re.IGNORECASE),
    re.compile(r"^whatsapp\s+chat\s+with\s+", re.IGNORECASE),
    re.compile(r"^whatsapp\s+chat\s*[-–—]\s*", re.IGNORECASE),
    re.compile(r"^чат\s+whatsapp\s*[-–—]\s*", re.IGNORECASE),
)

_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".heic", ".heif", ".tif", ".tiff", ".avif"}
_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}
_VOICE_EXTS = {".opus", ".ogg", ".oga", ".amr"}
_AUDIO_EXTS = {".mp3", ".wav", ".flac", ".wma", ".m4a", ".aac"}
_DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv",
    ".rtf", ".odt", ".ods", ".zip", ".rar", ".7z", ".tar", ".gz", ".apk", ".epub",
}

_EXTRA_MIMES: dict[str, str] = {
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".m4a": "audio/mp4",
    ".vcf": "text/vcard",
    ".amr": "audio/amr",
}


def _safe_fs_path(path: Path) -> Path:
    """Handle Windows long paths (>= 240 chars) and Cyrillic safely."""
    resolved = path.resolve()
    if os.name == "nt":
        s = str(resolved)
        if len(s) >= 240 and not s.startswith("\\\\?\\"):
            if s.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + s[2:])
            return Path("\\\\?\\" + s)
    return resolved


def _clean_invisible(text: str) -> str:
    """Strip BOM and bidi control characters, and normalize NBSP/NNBSP to ASCII space."""
    text = _INVISIBLE_RE.sub("", text)
    text = _NBSP_RE.sub(" ", text)
    return text


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    """Decode ZIP member filename cleanly even if created without UTF-8 flag (CP866/CP1251/UTF-8)."""
    variants = decode_zip_name_variants(info)
    return variants[0] if variants else info.filename


def _normalize_key_nfc(name: str) -> str:
    return unicodedata.normalize("NFC", _clean_invisible(name)).strip().casefold()


def _normalize_key_nfd(name: str) -> str:
    return unicodedata.normalize("NFD", _clean_invisible(name)).strip().casefold()


def _clean_chat_title(raw_name: str) -> str:
    name = unicodedata.normalize("NFC", _clean_invisible(raw_name)).strip()
    for pat in _CHAT_TITLE_PREFIXES:
        name = pat.sub("", name).strip()
    return name or "Чат WhatsApp"


def _make_external_id(title: str) -> str:
    norm = unicodedata.normalize("NFKC", _clean_invisible(title)).strip().lower().replace("ё", "е")
    norm = re.sub(r"\s+", " ", norm)
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"wa:{digest}"


def _classify_media_kind(filename: str) -> tuple[str, str | None]:
    clean_name = _clean_invisible(filename).strip()
    ext = Path(clean_name).suffix.lower()
    upper = Path(clean_name).name.upper()

    mime = _EXTRA_MIMES.get(ext) or mimetypes.guess_type(clean_name)[0]

    if ext == ".vcf":
        return "contact", mime or "text/vcard"
    if ext == ".webp":
        return "sticker", mime or "image/webp"
    if ext in _PHOTO_EXTS:
        return "photo", mime
    if ext in _VIDEO_EXTS:
        return "video", mime
    if ext in _VOICE_EXTS:
        return "voice", mime
    if ext in _AUDIO_EXTS:
        if upper.startswith("PTT-") or "-AUDIO-" in upper or upper.startswith("AUDIO-"):
            return "voice", mime
        return "audio", mime
    if ext in _DOC_EXTS:
        return "document", mime
    return "document", mime


@dataclass(slots=True)
class _RawHeader:
    p1_str: str
    p1: int
    sep: str
    p2: int
    p3_str: str
    p3: int
    hour: int
    minute: int
    second: int
    ampm: str | None
    body: str


def _parse_raw_header(line: str, style: str | None = None) -> tuple[str, _RawHeader] | None:
    """Try to parse a cleaned line as an iOS or Android WhatsApp message header.

    Supports non-ASCII Unicode digits (Arabic-Indic, Persian, Devanagari, Fullwidth),
    dot time separators (FI/IT), spaced AM/PM (a. m. / p. m.), and CJK prefix AM/PM.
    """
    if style == "ios":
        patterns = (("ios", _IOS_HEADER_RE),)
    elif style == "android":
        patterns = (("android", _ANDROID_HEADER_RE),)
    else:
        patterns = (("ios", _IOS_HEADER_RE), ("android", _ANDROID_HEADER_RE))

    # 1-to-1 Unicode digit translation preserves exact string indices for slicing original body.
    ascii_line = line.translate(_UNICODE_DIGITS_TRANS)

    for st, pat in patterns:
        m = pat.match(ascii_line)
        if not m:
            continue
        p1_s, sep, p2_s, p3_s, pre_ampm, h_s, _tsep, min_s, sec_s, suf_ampm, _body_ascii = m.groups()
        # Preserve original script characters inside message body
        body = line[m.start(11) :]
        ampm = pre_ampm or suf_ampm
        h = int(h_s)
        minute = int(min_s)
        second = int(sec_s) if sec_s is not None else 0
        if minute > 59 or second > 59:
            continue
        if ampm:
            if h < 1 or h > 12:
                continue
        else:
            if h > 23:
                continue
        return st, _RawHeader(
            p1_str=p1_s,
            p1=int(p1_s),
            sep=sep,
            p2=int(p2_s),
            p3_str=p3_s,
            p3=int(p3_s),
            hour=h,
            minute=minute,
            second=second,
            ampm=ampm,
            body=body,
        )
    return None


def _expand_year(val: int, raw: str) -> int:
    if len(raw) == 4:
        return val
    if val < 70:
        return 2000 + val
    return 1900 + val


def _to_24h(hour: int, ampm: str | None) -> int | None:
    if not ampm:
        return hour if 0 <= hour <= 23 else None
    norm = re.sub(r"[\s.]+", "", ampm.lower())
    if hour < 1 or hour > 12:
        return None
    if norm in ("am", "дп", "오전", "上午", "午前", "ص"):
        return 0 if hour == 12 else hour
    if norm in ("pm", "пп", "오후", "下午", "午後", "م"):
        return 12 if hour == 12 else hour + 12
    return None


def _resolve_datetime(
    hdr: _RawHeader,
    layout: str,
    tz_offset_minutes: int | None = None,
) -> datetime | None:
    """Resolve a _RawHeader into a UTC datetime under the given layout ('DMY', 'MDY', 'YMD')."""
    if len(hdr.p1_str) == 4:
        # Unambiguous 4-digit leading year (YYYY-MM-DD / YYYY. M. D.)
        year = hdr.p1
        month = hdr.p2
        day = hdr.p3
    elif layout == "YMD":
        if hdr.p1 <= 31:
            return None
        year = _expand_year(hdr.p1, hdr.p1_str)
        month = hdr.p2
        day = hdr.p3
    elif layout == "DMY":
        if len(hdr.p3_str) not in (2, 4):
            return None
        day = hdr.p1
        month = hdr.p2
        year = _expand_year(hdr.p3, hdr.p3_str)
    elif layout == "MDY":
        if len(hdr.p3_str) not in (2, 4):
            return None
        month = hdr.p1
        day = hdr.p2
        year = _expand_year(hdr.p3, hdr.p3_str)
    else:
        return None

    if year < 1990 or year > 2100 or month < 1 or month > 12 or day < 1 or day > 31:
        return None
    hour24 = _to_24h(hdr.hour, hdr.ampm)
    if hour24 is None:
        return None
    try:
        dt = datetime(year, month, day, hour24, hdr.minute, hdr.second, tzinfo=timezone.utc)
    except ValueError:
        return None
    if tz_offset_minutes is not None:
        dt = dt - timedelta(minutes=tz_offset_minutes)
    return dt


def _header_has_any_valid_date(hdr: _RawHeader) -> bool:
    return any(_resolve_datetime(hdr, layout) is not None for layout in ("DMY", "MDY", "YMD"))


def _detect_date_layout(headers: list[_RawHeader]) -> tuple[str, bool]:
    """Choose best date layout ('DMY', 'MDY', 'YMD') across all file headers.

    Returns (layout, is_ambiguous).
    """
    candidates = ("DMY", "MDY", "YMD")
    stats: dict[str, tuple[int, int, int, int, int]] = {}
    # tuple: (invalid_count, day_backward_jumps, ts_backward_jumps, span_days, month_changes)

    for layout in candidates:
        invalid = 0
        day_back = 0
        ts_back = 0
        prev_dt: datetime | None = None
        prev_day: date | None = None
        min_day: date | None = None
        max_day: date | None = None
        month_changes = 0
        prev_ym: tuple[int, int] | None = None

        for hdr in headers:
            dt = _resolve_datetime(hdr, layout)
            if dt is None:
                invalid += 1
                continue
            d = dt.date()
            if min_day is None or d < min_day:
                min_day = d
            if max_day is None or d > max_day:
                max_day = d
            if prev_day is not None and d < prev_day:
                day_back += 1
            if prev_dt is not None and dt < prev_dt:
                ts_back += 1
            ym = (d.year, d.month)
            if prev_ym is not None and ym != prev_ym:
                month_changes += 1
            prev_ym = ym
            prev_day = d
            prev_dt = dt

        span_days = (max_day - min_day).days if (min_day and max_day) else 0
        stats[layout] = (invalid, day_back, ts_back, span_days, month_changes)

    # Filter out layouts that failed every single header
    n = len(headers)
    viable = [lay for lay in candidates if stats[lay][0] < n]
    if not viable:
        return "DMY", True

    # 1. Primary: minimum invalid dates, then minimum day backward jumps, then minimum ts backward jumps
    best_hard = min((stats[lay][0], stats[lay][1], stats[lay][2]) for lay in viable)
    tied = [lay for lay in viable if (stats[lay][0], stats[lay][1], stats[lay][2]) == best_hard]

    if len(tied) == 1:
        return tied[0], False

    # 2. Still tied (typically DMY vs MDY when all numbers <= 12 and both are monotonic)
    sep_counts: dict[str, int] = {}
    has_ampm = False
    for hdr in headers:
        sep_counts[hdr.sep] = sep_counts.get(hdr.sep, 0) + 1
        if hdr.ampm:
            has_ampm = True
    dominant_sep = max(sep_counts, key=sep_counts.get) if sep_counts else "."

    # For dot separator, break ties toward DMY (standard across RU/EU).
    if dominant_sep == "." and "DMY" in tied:
        return "DMY", True

    # For slash separator with multiple distinct dates, check if one layout is dramatically
    # more compact (e.g. 1/2/25, 1/3/25, 1/4/25 -> 2 days under MDY vs 59 days under DMY).
    if "DMY" in tied and "MDY" in tied:
        dmy_span = stats["DMY"][3]
        mdy_span = stats["MDY"][3]
        distinct_days_dmy = len({_resolve_datetime(h, "DMY").date() for h in headers if _resolve_datetime(h, "DMY")})  # type: ignore[union-attr]
        if distinct_days_dmy >= 3:
            if mdy_span > 0 and dmy_span >= mdy_span * 5:
                return "MDY", False
            if dmy_span > 0 and mdy_span >= dmy_span * 5:
                return "DMY", False

        if dominant_sep == "/" and has_ampm:
            return "MDY", True
        return "DMY", True

    return tied[0], True


def _is_encryption_banner(text: str) -> bool:
    return any(p.search(text) for p in _ENCRYPTION_PATTERNS)


def _is_group_system_text(text: str) -> bool:
    return any(p.search(text) for p in _GROUP_SYSTEM_PATTERNS)


def _is_missed_call(text: str) -> bool:
    return bool(_MISSED_CALL_RE.match(text.strip()))


def _split_author_and_body(first_line: str) -> tuple[str, str, bool]:
    """Split first line of a message into (author, text, is_system_forced).

    Returns is_system_forced=True when no author separator exists or the line is an
    unattributed system banner.
    """
    stripped = first_line.strip()
    if _is_encryption_banner(stripped):
        return "", stripped, True

    m = _AUTHOR_SPLIT_RE.match(first_line)
    if not m:
        return "", first_line, True

    candidate_author = m.group(1).strip()
    candidate_text = (m.group(2) or "").strip()

    # Check if the "author" side is actually part of a system event with a colon
    # (e.g. "Вы изменили описание группы: ..." or "Alice changed the group description: ...")
    if _is_group_system_text(candidate_author):
        return "", first_line, True

    # On iOS, encryption banners and group system notices often prefix the chat name as "Author: ..."
    if _is_encryption_banner(candidate_text):
        return "", candidate_text, True
    if _is_group_system_text(candidate_text) and len(candidate_text) < 220:
        # Distinguish genuine group system text (e.g. "Иван создал(а) группу «X»") from normal chat
        # only when the text starts like a system notice or matches strict patterns without personal pronouns
        if re.search(
            r"(?:создал(?:\(а\)|а)? группу|добавил\(а\)|удалил\(а\)|created group|"
            r"изменил(?:\(а\)|а)? (?:тему|название|значок|описание) группы|"
            r"changed the (?:subject|group name|group description)|changed this group's icon|"
            r"присоединил(?:ся|ась) по ссылке|joined using this group's invite link|"
            r"исчезающие сообщения|disappearing messages|теперь администратор|now an admin)",
            candidate_text,
            re.IGNORECASE,
        ):
            return "", candidate_text, True

    return candidate_author, candidate_text, False


def _extract_url_entities(text: str) -> list[TextEntity]:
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


def _parse_poll(text: str) -> dict[str, object] | None:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    m = _POLL_HEADER_RE.match(lines[0])
    if not m:
        return None
    inline_question = m.group(1).strip()
    idx = 1
    if inline_question:
        question = inline_question
    elif idx < len(lines) and not _POLL_OPTION_RE.match(lines[idx]):
        question = lines[idx]
        idx += 1
    else:
        question = ""

    options: list[dict[str, object]] = []
    for ln in lines[idx:]:
        om = _POLL_OPTION_RE.match(ln)
        if om:
            opt_text = om.group(1).strip()
            votes = int(om.group(2)) if om.group(2) is not None else 0
            options.append({"text": opt_text, "voters": votes})

    if not question and not options:
        return None
    return {"question": question, "options": options}


class _MediaIndex:
    """Case-insensitive and Unicode NFC/NFD-tolerant media lookup over a zip or directory."""

    def __init__(self) -> None:
        self._exact: dict[str, tuple[str, int | None]] = {}
        self._by_nfc: dict[str, tuple[str, int | None]] = {}
        self._by_nfd: dict[str, tuple[str, int | None]] = {}
        self._open_fn: Callable[[str], BinaryIO | None] | None = None

    def register(self, relpath: str, size_bytes: int | None) -> None:
        norm_rel = relpath.replace("\\", "/")
        basename = norm_rel.rsplit("/", 1)[-1]
        entry = (norm_rel, size_bytes)
        self._exact.setdefault(norm_rel, entry)
        self._exact.setdefault(basename, entry)
        self._by_nfc.setdefault(_normalize_key_nfc(basename), entry)
        self._by_nfd.setdefault(_normalize_key_nfd(basename), entry)
        self._by_nfc.setdefault(_normalize_key_nfc(norm_rel), entry)
        self._by_nfd.setdefault(_normalize_key_nfd(norm_rel), entry)

    def set_opener(self, fn: Callable[[str], BinaryIO | None]) -> None:
        self._open_fn = fn

    def lookup(self, filename: str) -> tuple[str, int | None] | None:
        cleaned = _clean_invisible(filename).strip().replace("\\", "/")
        if not cleaned:
            return None
        hit = self._exact.get(cleaned)
        if hit:
            return hit
        base = cleaned.rsplit("/", 1)[-1]
        hit = self._exact.get(base)
        if hit:
            return hit
        hit = self._by_nfc.get(_normalize_key_nfc(base))
        if hit:
            return hit
        hit = self._by_nfd.get(_normalize_key_nfd(base))
        if hit:
            return hit
        return None

    def open(self, source_path: str) -> BinaryIO | None:
        if self._open_fn is None:
            return None
        return self._open_fn(source_path)


def _detect_text_encoding(sample: bytes) -> str | None:
    """Detect text encoding of a WhatsApp transcript, rejecting obvious binary payloads."""
    if sample.startswith(b"\xff\xfe") or sample.startswith(b"\xfe\xff"):
        return "utf-16"
    if b"\x00" in sample[:4096]:
        return None
    try:
        sample.decode("utf-8-sig")
        return "utf-8-sig"
    except UnicodeDecodeError:
        # Handle mid-character cut at sample boundary
        for trim in (1, 2, 3):
            if len(sample) > trim:
                try:
                    sample[:-trim].decode("utf-8-sig")
                    return "utf-8-sig"
                except UnicodeDecodeError:
                    continue
    return "utf-8-sig"


def _looks_like_whatsapp_text(stream: TextIO, max_lines: int = 60) -> bool:
    """Quick validation that a text stream contains at least one valid WhatsApp header line."""
    non_empty = 0
    for raw_line in stream:
        line = _clean_invisible(raw_line).rstrip("\r\n")
        if not line.strip():
            continue
        non_empty += 1
        parsed = _parse_raw_header(line)
        if parsed is not None and _header_has_any_valid_date(parsed[1]):
            return True
        if non_empty >= max_lines:
            break
    return False


def _txt_candidate_priority(relpath: str) -> tuple[int, int, str]:
    """Lower tuple sorts first: prefer _chat.txt, then WhatsApp Chat*.txt, then shallow paths."""
    norm = relpath.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    depth = len(parts)
    base_lower = parts[-1].lower() if parts else ""
    if base_lower == "_chat.txt":
        rank = 0
    elif base_lower == "chat.txt":
        rank = 1
    elif base_lower.startswith(("whatsapp chat", "чат whatsapp")):
        rank = 2
    else:
        rank = 3
    return (rank, depth, base_lower)


def _is_junk_zip_entry(decoded_name: str) -> bool:
    norm = decoded_name.replace("\\", "/")
    if norm.endswith("/"):
        return True
    parts = norm.split("/")
    if any(p == "__MACOSX" or p.startswith("._") for p in parts):
        return True
    return False


@dataclass(slots=True)
class _Pass1Summary:
    style: str
    layout: str
    ambiguous_date: bool
    total_messages: int
    participants: list[str]
    is_group: bool


class WhatsAppParser(BaseParser):
    """Streaming parser for WhatsApp chat exports (Android & iOS; RU, EN & regional locales)."""

    name = Source.WHATSAPP.value
    display_name = "WhatsApp"
    priority = 40

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        fs_target = _safe_fs_path(target)
        if not fs_target.exists():
            return False

        if fs_target.is_file():
            suffix = target.suffix.lower()
            if suffix == ".zip":
                return self._can_parse_zip(fs_target)
            if suffix == ".txt":
                return self._can_parse_txt_file(fs_target)
            return False

        if fs_target.is_dir():
            return self._find_chat_txt_in_dir(fs_target) is not None

        return False

    def _can_parse_txt_file(self, txt_path: Path) -> bool:
        try:
            with open(txt_path, "rb") as fb:
                sample = fb.read(8192)
            enc = _detect_text_encoding(sample)
            if enc is None:
                return False
            with open(txt_path, "r", encoding=enc, errors="replace") as ft:
                return _looks_like_whatsapp_text(ft)
        except OSError:
            return False

    def _can_parse_zip(self, zip_path: Path) -> bool:
        try:
            if not zipfile.is_zipfile(zip_path):
                return False
            with zipfile.ZipFile(zip_path, "r") as zf:
                return self._find_chat_txt_in_zip(zf) is not None
        except (OSError, zipfile.BadZipFile):
            return False

    def _find_chat_txt_in_zip(self, zf: zipfile.ZipFile) -> tuple[zipfile.ZipInfo, str] | None:
        candidates: list[tuple[tuple[int, int, str], zipfile.ZipInfo, str]] = []
        has_telegram_result_json = False
        for info in zf.infolist():
            decoded = _decode_zip_name(info)
            if _is_junk_zip_entry(decoded):
                continue
            norm = decoded.replace("\\", "/")
            parts = [p for p in norm.split("/") if p]
            if parts and parts[-1].lower() == "result.json" and len(parts) <= 2:
                has_telegram_result_json = True
            if decoded.lower().endswith(".txt"):
                candidates.append((_txt_candidate_priority(decoded), info, decoded))

        candidates.sort(key=lambda item: item[0])
        for prio, info, decoded in candidates:
            # Avoid hijacking a Telegram export zip that happens to contain a .txt attachment in files/
            if has_telegram_result_json and prio[0] > 2:
                continue
            try:
                with zf.open(info, "r") as fb:
                    sample = fb.read(8192)
                enc = _detect_text_encoding(sample)
                if enc is None:
                    continue
                with zf.open(info, "r") as fb:
                    with io.TextIOWrapper(fb, encoding=enc, errors="replace") as ft:
                        if _looks_like_whatsapp_text(ft):
                            return info, decoded
            except (OSError, zipfile.BadZipFile, RuntimeError):
                continue
        return None

    def _find_chat_txt_in_dir(self, dir_path: Path) -> Path | None:
        candidates: list[tuple[tuple[int, int, str], Path]] = []
        has_telegram_result_json = (dir_path / "result.json").is_file()
        try:
            # Scan root and one level deep (covers unpacked exports with a wrapper folder)
            for root_str, dirs, files in os.walk(dir_path):
                root = Path(root_str)
                try:
                    rel_parts = root.relative_to(dir_path).parts
                except ValueError:
                    rel_parts = ()
                if any(p == "__MACOSX" for p in rel_parts):
                    dirs[:] = []
                    continue
                if len(rel_parts) >= 2:
                    dirs[:] = []
                for fname in files:
                    if fname.startswith("._"):
                        continue
                    if len(rel_parts) <= 1 and fname.lower() == "result.json":
                        has_telegram_result_json = True
                    if fname.lower().endswith(".txt"):
                        fpath = root / fname
                        rel = "/".join((*rel_parts, fname))
                        candidates.append((_txt_candidate_priority(rel), fpath))
        except OSError:
            return None

        candidates.sort(key=lambda item: item[0])
        for prio, fpath in candidates:
            if has_telegram_result_json and prio[0] > 2:
                continue
            if self._can_parse_txt_file(fpath):
                return fpath
        return None

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        fs_target = _safe_fs_path(target)
        if not fs_target.exists():
            raise ExportFormatError(
                f"Файл или папка не найдены: {target}",
                source_hint=self.name,
                guide_key="whatsapp",
            )

        tz_offset_minutes = parse_tz_offset_minutes(options)
        source_tz = format_utc_offset(tz_offset_minutes) if tz_offset_minutes is not None else None

        stack = ExitStack()
        try:
            open_text_cb, media_index, chat_title, warnings = self._prepare_source(
                target, fs_target, stack
            )
            if progress_cb:
                progress_cb(0, None, "Анализ формата дат WhatsApp...")

            pass1 = self._run_pass1(open_text_cb)
            if pass1 is None or pass1.total_messages == 0:
                raise ExportFormatError(
                    "Этот файл не похож на экспорт переписки WhatsApp: не найдены строки с датой и временем сообщений.",
                    source_hint=self.name,
                    guide_key="whatsapp",
                )

            if pass1.ambiguous_date:
                warnings.append(
                    ParseWarning(
                        code="ambiguous_date_format",
                        message=(
                            f"Формат даты в файле неоднозначен (все числа дня и месяца <= 12); "
                            f"выбран вариант {pass1.layout}."
                        ),
                    )
                )

            external_id = _make_external_id(chat_title)
            chat_type = "group" if (pass1.is_group or len(pass1.participants) > 2) else "personal"
            chat_info = ChatInfo(
                source=Source.WHATSAPP.value,
                external_id=external_id,
                title=chat_title,
                chat_type=chat_type,
                participants=pass1.participants,
            )

            def _chat_iter() -> Iterator[ParsedChat]:
                msg_iter = self._iter_messages(
                    open_text_cb=open_text_cb,
                    pass1=pass1,
                    external_id=external_id,
                    media_index=media_index,
                    warnings=warnings,
                    progress_cb=progress_cb,
                    tz_offset_minutes=tz_offset_minutes,
                    source_tz=source_tz,
                )
                yield ParsedChat(
                    chat=chat_info,
                    messages=msg_iter,
                    media_opener=media_index.open,
                    warnings=warnings,
                )

            return ParseSession(_chat_iter(), close_cb=stack.close)
        except Exception:
            stack.close()
            raise

    def _prepare_source(
        self,
        orig_target: Path,
        fs_target: Path,
        stack: ExitStack,
    ) -> tuple[Callable[[], TextIO], _MediaIndex, str, list[ParseWarning]]:
        warnings: list[ParseWarning] = []
        media_index = _MediaIndex()

        if fs_target.is_file() and orig_target.suffix.lower() == ".zip":
            try:
                zf = stack.enter_context(zipfile.ZipFile(fs_target, "r"))
            except (OSError, zipfile.BadZipFile) as exc:
                raise ExportFormatError(
                    "Архив повреждён или не является ZIP-файлом. Попробуйте экспортировать чат из WhatsApp заново.",
                    source_hint=self.name,
                    guide_key="whatsapp",
                ) from exc

            found = self._find_chat_txt_in_zip(zf)
            if found is None:
                raise ExportFormatError(
                    "В ZIP-архиве не найден файл переписки WhatsApp (.txt). Проверьте, что вы выбрали экспорт чата из WhatsApp.",
                    source_hint=self.name,
                    guide_key="whatsapp",
                )
            chat_info_entry, chat_decoded_name = found

            with zf.open(chat_info_entry, "r") as fb:
                enc = _detect_text_encoding(fb.read(8192)) or "utf-8-sig"

            # Map ALL decoded encoding variants (UTF-8, CP866, CP1251, NFC/NFD) -> ZipInfo
            zip_lookup: dict[str, zipfile.ZipInfo] = {}
            for info in zf.infolist():
                if info.filename == chat_info_entry.filename:
                    continue
                variants = decode_zip_name_variants(info)
                if any(_is_junk_zip_entry(v) for v in variants):
                    continue
                for decoded in variants:
                    norm_rel = decoded.replace("\\", "/")
                    zip_lookup.setdefault(norm_rel, info)
                    media_index.register(norm_rel, info.file_size)

            def _zip_media_opener(relpath: str) -> BinaryIO | None:
                zinfo = zip_lookup.get(relpath)
                if zinfo is None:
                    return None
                try:
                    return zf.open(zinfo, "r")
                except (OSError, KeyError, zipfile.BadZipFile):
                    return None

            media_index.set_opener(_zip_media_opener)

            def _open_zip_txt() -> TextIO:
                raw = zf.open(chat_info_entry, "r")
                return io.TextIOWrapper(raw, encoding=enc, errors="replace", newline="")

            chat_title = self._derive_title_from_zip(orig_target, chat_decoded_name)
            return _open_zip_txt, media_index, chat_title, warnings

        if fs_target.is_dir():
            chat_txt = self._find_chat_txt_in_dir(fs_target)
            if chat_txt is None:
                raise ExportFormatError(
                    "В выбранной папке не найден файл переписки WhatsApp (.txt). Убедитесь, что в папке есть файл _chat.txt или «Чат WhatsApp с ...txt».",
                    source_hint=self.name,
                    guide_key="whatsapp",
                )
            with open(chat_txt, "rb") as fb:
                enc = _detect_text_encoding(fb.read(8192)) or "utf-8-sig"

            disk_lookup: dict[str, Path] = {}
            chat_txt_resolved = chat_txt.resolve()
            for root_str, dirs, files in os.walk(fs_target):
                root = Path(root_str)
                dirs[:] = [d for d in dirs if d != "__MACOSX"]
                for fname in files:
                    if fname.startswith("._"):
                        continue
                    fpath = root / fname
                    if fpath.resolve() == chat_txt_resolved:
                        continue
                    try:
                        rel = fpath.relative_to(fs_target).as_posix()
                    except ValueError:
                        rel = fname
                    try:
                        size = fpath.stat().st_size
                    except OSError:
                        size = None
                    disk_lookup[rel] = fpath
                    media_index.register(rel, size)

            def _dir_media_opener(relpath: str) -> BinaryIO | None:
                fpath = disk_lookup.get(relpath)
                if fpath is None:
                    return None
                try:
                    return open(_safe_fs_path(fpath), "rb")
                except OSError:
                    return None

            media_index.set_opener(_dir_media_opener)

            def _open_dir_txt() -> TextIO:
                return open(chat_txt, "r", encoding=enc, errors="replace", newline="")

            chat_title = self._derive_title_from_dir(orig_target, chat_txt)
            return _open_dir_txt, media_index, chat_title, warnings

        if fs_target.is_file():
            if orig_target.suffix.lower() != ".txt":
                raise ExportFormatError(
                    "Неподдерживаемый формат файла для WhatsApp. Выберите .zip архив, папку с экспортом или текстовый файл .txt.",
                    source_hint=self.name,
                    guide_key="whatsapp",
                )
            try:
                with open(fs_target, "rb") as fb:
                    sample = fb.read(8192)
            except OSError as exc:
                raise ExportFormatError(
                    f"Не удалось открыть файл: {orig_target}",
                    source_hint=self.name,
                    guide_key="whatsapp",
                ) from exc

            enc = _detect_text_encoding(sample)
            if enc is None:
                raise ExportFormatError(
                    "Этот файл не является текстовым экспортом WhatsApp (обнаружены бинарные данные).",
                    source_hint=self.name,
                    guide_key="whatsapp",
                )

            # Index sibling files in the same directory so a standalone .txt inside an export folder still links media
            parent_dir = fs_target.parent
            disk_lookup_txt: dict[str, Path] = {}
            target_resolved = fs_target.resolve()
            try:
                for entry in parent_dir.iterdir():
                    if not entry.is_file() or entry.name.startswith("._"):
                        continue
                    if entry.resolve() == target_resolved:
                        continue
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        size = None
                    disk_lookup_txt[entry.name] = entry
                    media_index.register(entry.name, size)
            except OSError:
                pass

            def _txt_media_opener(relpath: str) -> BinaryIO | None:
                fpath = disk_lookup_txt.get(relpath)
                if fpath is None:
                    return None
                try:
                    return open(_safe_fs_path(fpath), "rb")
                except OSError:
                    return None

            media_index.set_opener(_txt_media_opener)

            def _open_txt() -> TextIO:
                return open(fs_target, "r", encoding=enc, errors="replace", newline="")

            chat_title = self._derive_title_from_txt(orig_target)
            return _open_txt, media_index, chat_title, warnings

        raise ExportFormatError(
            "Не удалось распознать источник экспорта WhatsApp.",
            source_hint=self.name,
            guide_key="whatsapp",
        )

    @staticmethod
    def _derive_title_from_zip(zip_path: Path, chat_decoded_name: str) -> str:
        norm = chat_decoded_name.replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        txt_stem = Path(parts[-1]).stem if parts else ""
        if txt_stem.lower() not in ("_chat", "chat", ""):
            return _clean_chat_title(txt_stem)
        if len(parts) >= 2 and parts[-2].lower() not in ("", "."):
            return _clean_chat_title(parts[-2])
        return _clean_chat_title(zip_path.stem)

    @staticmethod
    def _derive_title_from_dir(dir_path: Path, chat_txt: Path) -> str:
        txt_stem = chat_txt.stem
        if txt_stem.lower() not in ("_chat", "chat", ""):
            return _clean_chat_title(txt_stem)
        if chat_txt.parent.resolve() != dir_path.resolve() and chat_txt.parent.name:
            return _clean_chat_title(chat_txt.parent.name)
        return _clean_chat_title(dir_path.name)

    @staticmethod
    def _derive_title_from_txt(txt_path: Path) -> str:
        stem = txt_path.stem
        if stem.lower() not in ("_chat", "chat", ""):
            return _clean_chat_title(stem)
        if txt_path.parent.name:
            return _clean_chat_title(txt_path.parent.name)
        return "Чат WhatsApp"

    def _run_pass1(self, open_text_cb: Callable[[], TextIO]) -> _Pass1Summary | None:
        """Pass 1: scan entire file to detect header style, date layout, participants, and count."""
        ios_headers: list[_RawHeader] = []
        android_headers: list[_RawHeader] = []

        with open_text_cb() as ft:
            for raw_line in ft:
                line = _clean_invisible(raw_line).rstrip("\r\n")
                if not line:
                    continue
                parsed = _parse_raw_header(line)
                if parsed is None:
                    continue
                st, hdr = parsed
                if not _header_has_any_valid_date(hdr):
                    continue
                if st == "ios":
                    ios_headers.append(hdr)
                else:
                    android_headers.append(hdr)

        if not ios_headers and not android_headers:
            return None

        if len(ios_headers) >= len(android_headers):
            style = "ios"
            headers = ios_headers
        else:
            style = "android"
            headers = android_headers

        layout, ambiguous = _detect_date_layout(headers)

        # Count valid headers under chosen layout, collect participants and detect group events
        participants_seen: dict[str, None] = {}
        is_group = False
        valid_count = 0

        for hdr in headers:
            if _resolve_datetime(hdr, layout) is None:
                continue
            valid_count += 1
            author, text, forced_sys = _split_author_and_body(hdr.body)
            if forced_sys:
                if _is_group_system_text(text):
                    is_group = True
            elif author:
                if not _is_missed_call(text):
                    participants_seen.setdefault(author, None)

        return _Pass1Summary(
            style=style,
            layout=layout,
            ambiguous_date=ambiguous,
            total_messages=valid_count,
            participants=list(participants_seen.keys()),
            is_group=is_group,
        )

    def _iter_messages(
        self,
        open_text_cb: Callable[[], TextIO],
        pass1: _Pass1Summary,
        external_id: str,
        media_index: _MediaIndex,
        warnings: list[ParseWarning],
        progress_cb: Callable[[int, int | None, str], None] | None,
        tz_offset_minutes: int | None = None,
        source_tz: str | None = None,
    ) -> Iterator[Message]:
        """Pass 2: stream normalized Message objects one-by-one."""
        current_dt: datetime | None = None
        current_first_body: str = ""
        current_extra_lines: list[str] = []
        seq = 0
        total = pass1.total_messages

        def _flush() -> Message:
            nonlocal seq
            seq += 1
            return self._build_message(
                seq=seq,
                external_id=external_id,
                dt_utc=current_dt,  # type: ignore[arg-type]
                source_tz=source_tz,
                first_body=current_first_body,
                extra_lines=current_extra_lines,
                media_index=media_index,
            )

        with open_text_cb() as ft:
            for raw_line in ft:
                line = _clean_invisible(raw_line).rstrip("\r\n")
                parsed = _parse_raw_header(line, style=pass1.style)
                dt_utc: datetime | None = None
                if parsed is not None:
                    dt_utc = _resolve_datetime(parsed[1], pass1.layout, tz_offset_minutes=tz_offset_minutes)

                if parsed is not None and dt_utc is not None:
                    if current_dt is not None:
                        msg = _flush()
                        if progress_cb and (seq == 1 or seq % 500 == 0 or seq == total):
                            progress_cb(seq, total, f"Разбор WhatsApp: {seq}/{total}")
                        yield msg
                    current_dt = dt_utc
                    current_first_body = parsed[1].body
                    current_extra_lines = []
                else:
                    if current_dt is not None:
                        current_extra_lines.append(line)
                    elif line.strip():
                        warnings.append(
                            ParseWarning(
                                code="orphan_leading_line",
                                message="Строка до первого сообщения с датой пропущена.",
                                context=line[:120],
                            )
                        )

            if current_dt is not None:
                msg = _flush()
                if progress_cb:
                    progress_cb(seq, total, f"Разбор WhatsApp: {seq}/{total}")
                yield msg

    def _build_message(
        self,
        seq: int,
        external_id: str,
        dt_utc: datetime,
        source_tz: str | None,
        first_body: str,
        extra_lines: list[str],
        media_index: _MediaIndex,
    ) -> Message:
        author, first_text, forced_sys = _split_author_and_body(first_body)

        if extra_lines:
            raw_text = first_text + "\n" + "\n".join(extra_lines) if first_text else "\n".join(extra_lines)
        else:
            raw_text = first_text

        raw_text = raw_text.strip("\r\n")
        msg_id = f"wa-{seq}"

        # 1. System messages (unattributed lines, encryption banners, group events)
        if forced_sys:
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author="",
                text=raw_text.strip(),
                type=MessageType.SYSTEM,
            )

        # Strip optional WhatsApp edited marker
        edited_dt: datetime | None = None
        extra: dict[str, object] = {}
        if _EDITED_MARKER_RE.search(raw_text):
            raw_text = _EDITED_MARKER_RE.sub("", raw_text).rstrip()
            edited_dt = dt_utc
            extra["edited_marker"] = True

        stripped_text = raw_text.strip()

        # 2. Missed calls (even if iOS attributed them to an author; kept MessageType.SYSTEM for compat)
        if _is_missed_call(stripped_text):
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=stripped_text,
                type=MessageType.SYSTEM,
                edited=edited_dt,
                extra=extra,
            )

        # 3. Deleted messages
        if stripped_text.lower() in _DELETED_MARKERS:
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=stripped_text,
                type=MessageType.DELETED,
                edited=edited_dt,
                extra=extra,
            )

        # 3b. View Once photo/video
        vo_kind = _VIEW_ONCE_MAP.get(stripped_text.lower())
        if vo_kind is not None:
            extra["view_once"] = True
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text="",
                type=MessageType.MEDIA,
                media=[
                    MediaItem(
                        kind=vo_kind,
                        filename="",
                        source_path=None,
                        mime_type=None,
                        missing=True,
                        missing_reason="одноразовый просмотр (View Once)",
                    )
                ],
                edited=edited_dt,
                extra=extra,
            )

        # 4. Polls (ОПРОС: / POLL:)
        poll_data = _parse_poll(stripped_text)
        if poll_data is not None:
            extra["poll"] = poll_data
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=stripped_text,
                type=MessageType.POLL,
                edited=edited_dt,
                extra=extra,
            )

        # 5. Attachments & Omitted Media (preserving multiline captions!)
        media_items, caption_text = self._extract_media_and_caption(raw_text, media_index)
        if media_items:
            msg_type = self._message_type_for_media(media_items)
            if msg_type == MessageType.CONTACT and media_items[0].filename:
                extra["contact"] = {"name": Path(media_items[0].filename).stem}
            entities = _extract_url_entities(caption_text) if caption_text else []
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=caption_text,
                entities=entities,
                type=msg_type,
                media=media_items,
                edited=edited_dt,
                extra=extra,
            )

        # 6. Location messages
        loc_match = _LOCATION_LINE_RE.match(stripped_text)
        if loc_match:
            url = loc_match.group(1)
            loc_info: dict[str, object] = {"url": url}
            coords = _COORDS_RE.search(url)
            if coords:
                loc_info["latitude"] = float(coords.group(1))
                loc_info["longitude"] = float(coords.group(2))
            extra["location"] = loc_info
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=stripped_text,
                entities=_extract_url_entities(stripped_text),
                type=MessageType.LOCATION,
                edited=edited_dt,
                extra=extra,
            )

        if _LIVE_LOCATION_RE.match(stripped_text):
            extra["location"] = {"live": True}
            return Message(
                source=Source.WHATSAPP.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                source_tz=source_tz,
                author=author,
                text=stripped_text,
                type=MessageType.LOCATION,
                edited=edited_dt,
                extra=extra,
            )

        # 7. Plain / formatted text message
        return Message(
            source=Source.WHATSAPP.value,
            chat_id=external_id,
            msg_id=msg_id,
            timestamp_utc=dt_utc,
            source_tz=source_tz,
            author=author,
            text=stripped_text,
            entities=_extract_url_entities(stripped_text),
            type=MessageType.TEXT,
            edited=edited_dt,
            extra=extra,
        )

    def _extract_media_and_caption(
        self,
        raw_text: str,
        media_index: _MediaIndex,
    ) -> tuple[list[MediaItem], str]:
        lines = raw_text.split("\n")
        media: list[MediaItem] = []
        caption_lines: list[str] = []

        for line in lines:
            stripped = line.strip()
            low = stripped.lower()

            # Check omitted media markers
            omitted_kind = _OMITTED_MEDIA_MAP.get(low)
            if omitted_kind is not None:
                media.append(
                    MediaItem(
                        kind=omitted_kind,
                        filename="",
                        source_path=None,
                        mime_type=None,
                        missing=True,
                        missing_reason="медиа не экспортировано",
                    )
                )
                continue

            # Check iOS <прикреплено: file> / <attached: file> (may share line with caption)
            ios_matches = list(_IOS_ATTACH_RE.finditer(line))
            if ios_matches:
                for m in ios_matches:
                    fname = _clean_invisible(m.group(1)).strip()
                    media.append(self._make_attachment_item(fname, media_index))
                remainder = _IOS_ATTACH_RE.sub("", line).strip()
                if remainder:
                    caption_lines.append(remainder)
                continue

            # Check Android `file (файл приложен)` / `file (file attached)`
            and_match = _ANDROID_ATTACH_RE.match(line)
            if and_match:
                fname = _clean_invisible(and_match.group(1)).strip()
                media.append(self._make_attachment_item(fname, media_index))
                continue

            caption_lines.append(line)

        if not media:
            return [], raw_text.strip()

        # Trim leading/trailing empty caption lines while preserving internal multiline structure
        while caption_lines and not caption_lines[0].strip():
            caption_lines.pop(0)
        while caption_lines and not caption_lines[-1].strip():
            caption_lines.pop()

        return media, "\n".join(caption_lines)

    @staticmethod
    def _make_attachment_item(filename: str, media_index: _MediaIndex) -> MediaItem:
        kind, mime = _classify_media_kind(filename)
        hit = media_index.lookup(filename)
        if hit is not None:
            relpath, size_bytes = hit
            return MediaItem(
                kind=kind,
                filename=filename,
                source_path=relpath,
                mime_type=mime,
                missing=False,
                missing_reason=None,
                size_bytes=size_bytes,
            )
        return MediaItem(
            kind=kind,
            filename=filename,
            source_path=None,
            mime_type=mime,
            missing=True,
            missing_reason="файл не найден в экспорте",
        )

    @staticmethod
    def _message_type_for_media(media: list[MediaItem]) -> MessageType:
        kinds = {m.kind for m in media}
        if kinds == {"contact"}:
            return MessageType.CONTACT
        if kinds == {"sticker"}:
            return MessageType.STICKER
        return MessageType.MEDIA
