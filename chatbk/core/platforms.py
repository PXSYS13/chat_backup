"""Centralized platform metadata registry for built-in and custom sources in Чат БК."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

CUSTOM_PREFIX = "custom:"
_CUSTOM_SLUG_BODY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

_CYRILLIC_TRANSLIT: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


@dataclass(frozen=True, slots=True)
class PlatformMeta:
    """Display, color, import, and sync capabilities for a messenger/social platform."""

    slug: str
    display_name: str
    short_label: str
    color_light: str
    color_dark: str
    category: str = "messenger"  # messenger | social | workspace | other
    builtin: bool = True
    import_formats: tuple[str, ...] = ()
    supports_sync: bool = False
    connector_types: tuple[str, ...] = ()
    guide_steps: tuple[str, ...] = ()

    def to_dict(
        self,
        *,
        chats_count: int = 0,
        messages_count: int = 0,
    ) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "display_name": self.display_name,
            "short_label": self.short_label,
            "color_light": self.color_light,
            "color_dark": self.color_dark,
            "category": self.category,
            "builtin": self.builtin,
            "is_custom": not self.builtin,
            "import_formats": list(self.import_formats),
            "supports_sync": self.supports_sync,
            "connector_types": list(self.connector_types),
            "guide_steps": list(self.guide_steps),
            "chats_count": int(chats_count),
            "messages_count": int(messages_count),
        }


BUILTIN_PLATFORMS: tuple[PlatformMeta, ...] = (
    PlatformMeta(
        slug="whatsapp",
        display_name="WhatsApp",
        short_label="WA",
        color_light="#2c7350",
        color_dark="#86c3a1",
        category="messenger",
        builtin=True,
        import_formats=(".zip", ".txt", "folder"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Откройте нужный чат в WhatsApp на телефоне и нажмите меню чата → «Экспорт чата».",
            "Выберите «Прикрепить медиа» (для сохранения фото и голосовых) или «Без медиа».",
            "Передайте полученный .zip или .txt файл на компьютер (или через раздел «С телефона») и перетащите в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="telegram",
        display_name="Telegram",
        short_label="TG",
        color_light="#2d6596",
        color_dark="#8fb9e2",
        category="messenger",
        builtin=True,
        import_formats=("result.json", "messages.html", ".zip", "folder"),
        supports_sync=True,
        connector_types=("telegram_bot", "telegram_mtproto", "folder_watch"),
        guide_steps=(
            "Откройте Telegram Desktop → Настройки → Продвинутые настройки → «Экспорт данных Telegram» (или меню нужного чата → «Экспорт истории чата»).",
            "Выберите формат «Машиночитаемый JSON» (рекомендуется) или HTML и отметьте нужные типы медиа.",
            "Перетащите папку экспорта, файл result.json или ZIP-архив в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="vk",
        display_name="ВКонтакте",
        short_label="VK",
        color_light="#2b5b9e",
        color_dark="#85b2ec",
        category="social",
        builtin=True,
        import_formats=("messages*.html", ".json", ".zip", "folder"),
        supports_sync=True,
        connector_types=("vk_api", "folder_watch"),
        guide_steps=(
            "Перейдите в раздел «Защита данных» ВКонтакте (vk.com/data_protection) и запросите архив данных.",
            "Отметьте пункт «Сообщения» и скачайте готовый ZIP-архив.",
            "Перетащите ZIP-архив или распакованную папку messages/ в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="discord",
        display_name="Discord",
        short_label="DC",
        color_light="#52549c",
        color_dark="#a6a8e8",
        category="messenger",
        builtin=True,
        import_formats=(".json", "messages.csv", ".zip", "folder"),
        supports_sync=True,
        connector_types=("discord_bot", "folder_watch"),
        guide_steps=(
            "Для официального пакета откройте Настройки Discord → «Данные и конфиденциальность» → «Запросить все мои данные».",
            "Либо экспортируйте каналы и ЛС в JSON с помощью DiscordChatExporter.",
            "Перетащите ZIP-пакет данных Discord или JSON-файлы в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="instagram",
        display_name="Instagram",
        short_label="IG",
        color_light="#9e3c63",
        color_dark="#e394b3",
        category="social",
        builtin=True,
        import_formats=("message_*.json", ".zip", "folder"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Откройте Центр аккаунтов Meta → «Ваша информация и разрешения» → «Скачать вашу информацию».",
            "Выберите аккаунт Instagram, отметьте «Сообщения» и обязательно укажите формат JSON.",
            "Перетащите скачанный ZIP-архив или папку messages/inbox в Чат БК (кодировка кириллицы исправляется автоматически).",
        ),
    ),
    PlatformMeta(
        slug="facebook",
        display_name="Messenger",
        short_label="FB",
        color_light="#34609a",
        color_dark="#8cb5e6",
        category="social",
        builtin=True,
        import_formats=("message_*.json", ".zip", "folder"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Откройте Центр аккаунтов Meta → «Ваша информация и разрешения» → «Скачать вашу информацию».",
            "Выберите Facebook, отметьте «Сообщения» и формат JSON.",
            "Перетащите скачанный ZIP-архив или папку messages/ в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="viber",
        display_name="Viber",
        short_label="VB",
        color_light="#6c4b94",
        color_dark="#bc9fe0",
        category="messenger",
        builtin=True,
        import_formats=(".csv", ".zip", "viber.db"),
        supports_sync=True,
        connector_types=("viber_db", "folder_watch"),
        guide_steps=(
            "В мобильном Viber: Настройки → Вызовы и сообщения → «Отправить журнал сообщений» (создаст ZIP с CSV).",
            "Либо укажите локальную базу Viber Desktop (viber.db) — Чат БК читает её в безопасном режиме только для чтения.",
            "Перетащите CSV/ZIP или viber.db в Чат БК (или подключите автообновление в разделе «Подключения»).",
        ),
    ),
    PlatformMeta(
        slug="signal",
        display_name="Signal",
        short_label="SG",
        color_light="#2d5f9e",
        color_dark="#8bb6eb",
        category="messenger",
        builtin=True,
        import_formats=(".json", ".jsonl", ".csv", ".txt"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Экспортируйте локальный бэкап Signal в JSON, CSV или текстовый формат (например, через signalbackup-tools или sigexport).",
            "Сохраните папку с медиафайлами рядом с файлом экспорта, если нужны вложения.",
            "Перетащите файл или папку экспорта в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="twitter",
        display_name="X (Twitter)",
        short_label="X",
        color_light="#474a52",
        color_dark="#b4b7bf",
        category="social",
        builtin=True,
        import_formats=("direct-messages.js", ".json", ".zip"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Откройте Настройки X (Twitter) → «Ваш аккаунт» → «Скачать архив с вашими данными».",
            "Дождитесь готовности и скачайте ZIP-архив (содержит data/direct-messages.js).",
            "Перетащите ZIP-архив, папку data/ или файл direct-messages.js в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="slack",
        display_name="Slack",
        short_label="SL",
        color_light="#784369",
        color_dark="#d298c1",
        category="workspace",
        builtin=True,
        import_formats=("channels.json", ".zip", "folder"),
        supports_sync=True,
        connector_types=("slack_api", "folder_watch"),
        guide_steps=(
            "В Slack откройте Настройки рабочего пространства → «Import/Export Data» → «Export».",
            "Скачайте ZIP-архив экспорта с файлами users.json, channels.json и папками каналов.",
            "Перетащите ZIP-архив или папку в Чат БК (либо подключите Slack Web API в разделе «Подключения»).",
        ),
    ),
    PlatformMeta(
        slug="ok",
        display_name="Одноклассники",
        short_label="OK",
        color_light="#a85d22",
        color_dark="#e4a772",
        category="social",
        builtin=True,
        import_formats=(".html", ".json", ".zip", "folder"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(
            "Запросите выгрузку переписок из Одноклассников в формате HTML или JSON.",
            "Сохраните архив или папку сообщений на компьютер.",
            "Перетащите архив или файл в Чат БК.",
        ),
    ),
    PlatformMeta(
        slug="generic",
        display_name="CSV / JSON",
        short_label="Файл",
        color_light="#5b5f66",
        color_dark="#b0b4bc",
        category="other",
        builtin=True,
        import_formats=(".csv", ".tsv", ".json", ".jsonl"),
        supports_sync=True,
        connector_types=("http_feed", "folder_watch"),
        guide_steps=(
            "Подготовьте таблицу CSV/TSV или файл JSON/JSONL с колонками даты, автора и текста сообщения.",
            "Выберите файл в мастере импорта и проверьте автоматическое сопоставление колонок.",
            "При желании выберите свой источник (custom-платформу), чтобы сгруппировать переписки отдельно.",
        ),
    ),
)

BUILTIN_PLATFORMS_BY_SLUG: dict[str, PlatformMeta] = {
    meta.slug: meta for meta in BUILTIN_PLATFORMS
}
BUILTIN_PLATFORM_SLUGS: frozenset[str] = frozenset(BUILTIN_PLATFORMS_BY_SLUG.keys())

_PLATFORM_ALIASES: dict[str, str] = {
    "wa": "whatsapp",
    "tg": "telegram",
    "vkontakte": "vk",
    "dc": "discord",
    "ig": "instagram",
    "insta": "instagram",
    "fb": "facebook",
    "messenger": "facebook",
    "fb_messenger": "facebook",
    "facebook_messenger": "facebook",
    "vb": "viber",
    "sg": "signal",
    "x": "twitter",
    "x_twitter": "twitter",
    "twitter_dm": "twitter",
    "sl": "slack",
    "ok.ru": "ok",
    "ok_ru": "ok",
    "odnoklassniki": "ok",
    "csv": "generic",
    "json": "generic",
    "universal": "generic",
}


def list_builtin_platforms() -> list[PlatformMeta]:
    """Return all 12 built-in platforms in canonical display order."""
    return list(BUILTIN_PLATFORMS)


def normalize_platform_slug(slug: str | None) -> str:
    """Normalize a built-in platform alias or custom slug to canonical lowercase form."""
    if not slug:
        return "generic"
    cleaned = str(slug).strip().lower()
    if not cleaned:
        return "generic"
    if cleaned.startswith(CUSTOM_PREFIX):
        body = cleaned[len(CUSTOM_PREFIX) :].strip()
        return f"{CUSTOM_PREFIX}{body}" if body else "generic"
    if cleaned in BUILTIN_PLATFORMS_BY_SLUG:
        return cleaned
    if cleaned in _PLATFORM_ALIASES:
        return _PLATFORM_ALIASES[cleaned]
    return cleaned


def slugify_custom_name(raw_name: str) -> str:
    """Turn an arbitrary Russian/English platform name into a valid custom slug body."""
    lowered = str(raw_name or "").strip().lower()
    if lowered.startswith(CUSTOM_PREFIX):
        lowered = lowered[len(CUSTOM_PREFIX) :]
    translit = "".join(_CYRILLIC_TRANSLIT.get(ch, ch) for ch in lowered)
    body = re.sub(r"[^a-z0-9_-]+", "_", translit).strip("_-")
    if not body:
        body = "source"
    if not body[0].isalnum():
        body = "s" + body
    return body[:48]


def validate_custom_slug(slug: str) -> str:
    """Validate and canonicalize a custom platform slug, always returning ``custom:<slug>``."""
    raw = str(slug or "").strip().lower()
    if not raw:
        raise ValueError("Укажите идентификатор источника (slug).")
    body = raw[len(CUSTOM_PREFIX) :] if raw.startswith(CUSTOM_PREFIX) else raw
    body = body.strip()
    if not _CUSTOM_SLUG_BODY_RE.match(body):
        raise ValueError(
            "Идентификатор источника должен содержать только латинские буквы, цифры, «-» или «_» "
            "(от 1 до 48 символов, начинаться с буквы или цифры)."
        )
    if body in BUILTIN_PLATFORM_SLUGS or body in _PLATFORM_ALIASES:
        raise ValueError(f"Идентификатор «{body}» зарезервирован для встроенной платформы.")
    return f"{CUSTOM_PREFIX}{body}"


def sanitize_hex_color(value: str | None, default: str = "#5b5f66") -> str:
    """Validate a #RRGGBB hex color or fall back to ``default``."""
    if value and isinstance(value, str):
        candidate = value.strip()
        if _HEX_COLOR_RE.match(candidate):
            return candidate.lower()
    return default


def _coerce_custom_meta(raw: PlatformMeta | Mapping[str, Any]) -> PlatformMeta:
    if isinstance(raw, PlatformMeta):
        return raw
    slug = normalize_platform_slug(str(raw.get("slug") or ""))
    display = str(raw.get("display_name") or slug).strip() or slug
    short = str(raw.get("short_label") or display[:4].upper()).strip() or display[:4].upper()
    return PlatformMeta(
        slug=slug,
        display_name=display,
        short_label=short[:8],
        color_light=sanitize_hex_color(raw.get("color_light"), "#5b5f66"),
        color_dark=sanitize_hex_color(raw.get("color_dark"), "#b0b4bc"),
        category=str(raw.get("category") or "other").strip() or "other",
        builtin=False,
        import_formats=(".csv", ".tsv", ".json", ".jsonl"),
        supports_sync=True,
        connector_types=("http_feed", "folder_watch"),
        guide_steps=(),
    )


def get_platform_meta(
    slug: str | None,
    custom_map: Mapping[str, PlatformMeta | Mapping[str, Any]] | None = None,
) -> PlatformMeta:
    """Resolve platform metadata for any built-in, alias, custom, or unknown source slug."""
    norm = normalize_platform_slug(slug)
    builtin = BUILTIN_PLATFORMS_BY_SLUG.get(norm)
    if builtin is not None:
        return builtin

    if custom_map:
        raw_entry = custom_map.get(norm)
        if raw_entry is None and slug:
            raw_entry = custom_map.get(str(slug).strip())
        if raw_entry is None and not norm.startswith(CUSTOM_PREFIX):
            raw_entry = custom_map.get(f"{CUSTOM_PREFIX}{norm}")
        if raw_entry is not None:
            return _coerce_custom_meta(raw_entry)

    # Graceful fallback for unregistered custom or legacy sources.
    label_base = norm[len(CUSTOM_PREFIX) :] if norm.startswith(CUSTOM_PREFIX) else norm
    pretty = label_base.replace("_", " ").replace("-", " ").strip().title() or "Источник"
    short = (label_base[:4].upper() if label_base else "SRC")
    return PlatformMeta(
        slug=norm,
        display_name=pretty,
        short_label=short,
        color_light="#5b5f66",
        color_dark="#b0b4bc",
        category="other",
        builtin=False,
        import_formats=(".csv", ".tsv", ".json", ".jsonl"),
        supports_sync=False,
        connector_types=("folder_watch",),
        guide_steps=(),
    )


def format_source_label(
    source_or_sources: str | Sequence[str],
    custom_map: Mapping[str, PlatformMeta | Mapping[str, Any]] | None = None,
    *,
    sep: str = ", ",
    short: bool = False,
) -> str:
    """Format one or multiple source slugs into readable platform label(s)."""
    if isinstance(source_or_sources, str):
        meta = get_platform_meta(source_or_sources, custom_map)
        return meta.short_label if short else meta.display_name

    labels: list[str] = []
    seen: set[str] = set()
    for raw in source_or_sources:
        meta = get_platform_meta(str(raw), custom_map)
        lbl = meta.short_label if short else meta.display_name
        if lbl not in seen:
            seen.add(lbl)
            labels.append(lbl)
    return sep.join(labels)
