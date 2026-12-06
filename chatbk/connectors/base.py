"""Base abstractions, HTTP client, and secret-safe DTO helpers for ChatBK connectors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import io
import json
import threading
import time
from typing import Any, BinaryIO, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from chatbk.core.db import ArchiveDB
from chatbk.core.media import MediaStore
from chatbk.core.secrets import SecretStore


class ConnectorError(RuntimeError):
    """Base exception for connector configuration or transport failures."""


class HttpError(ConnectorError):
    """HTTP transport error returned by a remote API endpoint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.body = body


class WebhookAuthError(ConnectorError):
    """Raised when an incoming webhook request fails token verification."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class ConnectorFieldSpec:
    """Declarative field specification consumed by ConnectorDrawer.tsx."""

    key: str
    label: str
    type: str = "text"  # text | password | path | number | select | checkbox | textarea
    required: bool = False
    secret: bool = False
    placeholder: str = ""
    help: str = ""
    default: Any = None
    options: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "required": self.required,
            "secret": self.secret,
        }
        if self.placeholder:
            out["placeholder"] = self.placeholder
        if self.help:
            out["help"] = self.help
        if self.default is not None:
            out["default"] = self.default
        if self.options:
            out["options"] = [dict(o) for o in self.options]
        return out


@dataclass(frozen=True, slots=True)
class ConnectorCapability:
    """Descriptor returned by GET /api/connectors matching ConnectorCapability in types.ts."""

    connector_type: str
    platform: str
    display_name: str
    description: str
    category: str = "api"  # local | api | webhook
    available: bool = True
    missing_dependency: str | None = None
    install_hint: str | None = None
    supports_auth_flow: bool = False
    supports_schedule: bool = True
    requires_secret: bool = False
    fields: tuple[ConnectorFieldSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "connector_type": self.connector_type,
            "platform": self.platform,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "available": self.available,
            "missing_dependency": self.missing_dependency,
            "supports_auth_flow": self.supports_auth_flow,
            "supports_schedule": self.supports_schedule,
            "requires_secret": self.requires_secret,
            "fields": [f.to_dict() for f in self.fields],
        }
        if self.install_hint:
            out["install_hint"] = self.install_hint
        return out


@dataclass(slots=True)
class ConnectorTestResult:
    """Result of POST /api/connections/<id>/test."""

    ok: bool
    account_info: dict[str, Any] | str | None = None
    message: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": bool(self.ok)}
        if self.account_info is not None:
            out["account_info"] = self.account_info
        if self.message:
            out["message"] = self.message
        if self.error:
            out["error"] = self.error
        return out


@dataclass(slots=True)
class ConnectorSyncResult:
    """Result of one connector sync execution."""

    status: str = "success"  # success | partial | error | cancelled
    chats_touched: int = 0
    added_messages: int = 0
    updated_messages: int = 0
    skipped_duplicates: int = 0
    media_saved: int = 0
    new_cursor: dict[str, Any] | None = None
    error_message: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ConnectorAuthResult:
    """Result of POST /api/connections/<id>/auth."""

    ok: bool
    auth_state: str
    message: str = ""
    error: str | None = None
    account_info: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": bool(self.ok),
            "auth_state": str(self.auth_state),
        }
        if self.message:
            out["message"] = self.message
        if self.error:
            out["error"] = self.error
        if self.account_info is not None:
            out["account_info"] = self.account_info
        return out


@dataclass(slots=True)
class HttpResponse:
    """Minimal HTTP response object returned by HttpClient."""

    status: int
    headers: dict[str, str]
    body: bytes

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def _parse_retry_after(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    cleaned = str(raw_value).strip()
    try:
        val = float(cleaned)
        if val >= 0:
            return val
    except ValueError:
        return None
    return None


class HttpClient:
    """Stdlib urllib HTTP client with bounded 429 Retry-After backoff and mock injection."""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        user_agent: str = "ChatBK/1.0 (+local-archive)",
        max_retries: int = 3,
        max_retry_wait: float = 15.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        transport: Callable[[str, str, dict[str, str], bytes | None, float], HttpResponse] | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self.max_retries = max(0, int(max_retries))
        self.max_retry_wait = max(0.0, float(max_retry_wait))
        self.sleep_fn = sleep_fn
        self._transport = transport

    def _raw_send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        data: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        if self._transport is not None:
            return self._transport(method, url, headers, data, timeout)

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return HttpResponse(
                    status=int(getattr(resp, "status", 200)),
                    headers=resp_headers,
                    body=resp.read(),
                )
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            try:
                err_body = exc.read()
            except Exception:
                err_body = b""
            return HttpResponse(
                status=int(exc.code),
                headers=resp_headers,
                body=err_body,
            )
        except urllib.error.URLError as exc:
            raise HttpError(f"Ошибка сети при обращении к {url}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise HttpError(f"Превышено время ожидания ответа от {url}.") from exc
        except OSError as exc:
            raise HttpError(f"Сетевая ошибка ({url}): {exc}") from exc

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        form_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        full_url = url
        if params:
            filtered = [(k, str(v)) for k, v in params.items() if v is not None]
            if filtered:
                qs = urllib.parse.urlencode(filtered)
                sep = "&" if "?" in full_url else "?"
                full_url = f"{full_url}{sep}{qs}"

        req_headers: dict[str, str] = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update({str(k): str(v) for k, v in headers.items()})

        payload: bytes | None = None
        if json_body is not None:
            payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif form_body is not None:
            pairs = [(k, str(v)) for k, v in form_body.items() if v is not None]
            payload = urllib.parse.urlencode(pairs).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")

        eff_timeout = float(timeout) if timeout is not None else self.timeout
        attempts = self.max_retries + 1

        for attempt in range(attempts):
            resp = self._raw_send(method.upper(), full_url, req_headers, payload, eff_timeout)
            if resp.status == 429 and attempt < self.max_retries:
                retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                if retry_after is None:
                    try:
                        parsed = resp.json()
                        if isinstance(parsed, dict) and parsed.get("retry_after") is not None:
                            retry_after = float(parsed["retry_after"])
                    except Exception:
                        retry_after = None
                wait_sec = min(
                    self.max_retry_wait,
                    retry_after if retry_after is not None else float(1.0 * (2**attempt)),
                )
                if wait_sec > 0:
                    self.sleep_fn(wait_sec)
                continue

            if 500 <= resp.status < 600 and attempt < self.max_retries:
                wait_sec = min(self.max_retry_wait, float(0.5 * (2**attempt)))
                if wait_sec > 0:
                    self.sleep_fn(wait_sec)
                continue

            if resp.status >= 400:
                body_preview = resp.text()[:400]
                retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                raise HttpError(
                    f"HTTP {resp.status} от {url}: {body_preview or 'ошибка сервера'}",
                    status_code=resp.status,
                    retry_after=retry_after,
                    body=body_preview,
                )
            return resp

        raise HttpError(f"Превышено число повторов запроса к {url}.")

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        resp = self.request("GET", url, params=params, headers=headers, timeout=timeout)
        try:
            return resp.json()
        except Exception as exc:
            raise HttpError(
                f"Некорректный JSON в ответе от {url}.",
                status_code=resp.status,
                body=resp.text()[:300],
            ) from exc

    def post_json(
        self,
        url: str,
        *,
        json_body: Any = None,
        form_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        resp = self.request(
            "POST",
            url,
            headers=headers,
            json_body=json_body,
            form_body=form_body,
            timeout=timeout,
        )
        try:
            return resp.json()
        except Exception as exc:
            raise HttpError(
                f"Некорректный JSON в ответе от {url}.",
                status_code=resp.status,
                body=resp.text()[:300],
            ) from exc

    def get_bytes(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        resp = self.request("GET", url, headers=headers, timeout=timeout)
        if max_bytes is not None and len(resp.body) > max_bytes:
            raise HttpError(
                f"Файл превышает допустимый лимит размера ({max_bytes} байт).",
                status_code=resp.status,
            )
        return resp.body


def parse_id_list(value: Any) -> list[str]:
    """Normalize a list or comma/whitespace-separated string of IDs into a deduplicated list."""
    if value is None:
        return []
    raw_items: list[str] = []
    if isinstance(value, (list, tuple, set)):
        for item in value:
            s = str(item or "").strip()
            if s:
                raw_items.append(s)
    else:
        for chunk in str(value).replace(";", ",").replace("\n", ",").split(","):
            for part in chunk.strip().split():
                p = part.strip()
                if p:
                    raw_items.append(p)
    return list(dict.fromkeys(raw_items))


def download_url_media_opener(
    url_map: Mapping[str, str],
    http_client: HttpClient,
    *,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = 25 * 1024 * 1024,
) -> Callable[[str], BinaryIO | None]:
    """Create a ParsedChat.media_opener that fetches mapped attachment URLs into memory."""

    def _open(source_path: str) -> BinaryIO | None:
        url = url_map.get(source_path)
        if not url:
            return None
        try:
            raw = http_client.get_bytes(url, headers=headers, max_bytes=max_bytes)
        except Exception:
            return None
        return io.BytesIO(raw)

    return _open


def serialize_connection_dto(
    conn_row: Mapping[str, Any],
    secret_store: SecretStore,
    *,
    is_running: bool = False,
    base_url: str = "",
) -> dict[str, Any]:
    """Convert an ArchiveDB connection row into a secret-safe ConnectionDTO for the REST API.

    NEVER exposes raw tokens, secret values, or internal secret_ref identifiers.
    """
    secret_ref = conn_row.get("secret_ref")
    has_secret = bool(secret_ref and secret_store.has_secret(str(secret_ref)))
    secret_hint = secret_store.get_secret_hint(str(secret_ref)) if has_secret else ""
    conn_id = int(conn_row["id"])
    conn_type = str(conn_row["connector_type"])

    webhook_url: str | None = None
    if conn_type == "http_feed":
        clean_base = base_url.rstrip("/")
        webhook_url = f"{clean_base}/api/webhooks/{conn_id}" if clean_base else f"/api/webhooks/{conn_id}"

    # Strip any accidental secret-like keys from config as defense-in-depth.
    raw_cfg = conn_row.get("config")
    safe_cfg: dict[str, Any] = {}
    if isinstance(raw_cfg, Mapping):
        for k, v in raw_cfg.items():
            kl = str(k).lower()
            if any(tok in kl for tok in ("token", "secret", "password", "api_hash")):
                continue
            safe_cfg[str(k)] = v

    return {
        "id": conn_id,
        "platform": str(conn_row["platform"]),
        "connector_type": conn_type,
        "name": str(conn_row["name"]),
        "enabled": bool(conn_row["enabled"]),
        "schedule_minutes": int(conn_row["schedule_minutes"]),
        "config": safe_cfg,
        "has_secret": has_secret,
        "secret_hint": secret_hint or None,
        "secret_backend": secret_store.backend_name(),
        "auth_state": str(conn_row.get("auth_state") or "ready"),
        "is_running": bool(is_running),
        "last_run_at": conn_row.get("last_run_at"),
        "last_success_at": conn_row.get("last_success_at"),
        "last_error": conn_row.get("last_error"),
        "next_run_at": conn_row.get("next_run_at"),
        "consecutive_failures": int(conn_row.get("consecutive_failures") or 0),
        "total_synced_messages": int(conn_row.get("total_synced_messages") or 0),
        "webhook_url": webhook_url,
        "created_at": conn_row.get("created_at"),
        "updated_at": conn_row.get("updated_at"),
    }


class BaseConnector(ABC):
    """Abstract base class implemented by all local, API, and webhook connectors."""

    connector_type: str = ""
    platform: str = "generic"

    @abstractmethod
    def capability(self) -> ConnectorCapability:
        """Return static/dynamic capability metadata for GET /api/connectors."""

    @abstractmethod
    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        """Verify credentials or local path availability without mutating archive data."""

    @abstractmethod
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
        """Run an incremental sync and persist messages/media through ChatBK's importer pipeline."""

    def auth_step(
        self,
        connection: Mapping[str, Any],
        secrets: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        data_dir: Any = None,
        secret_store: SecretStore | None = None,
    ) -> ConnectorAuthResult:
        """Interactive authentication step (e.g. Telegram MTProto phone -> code -> 2FA)."""
        return ConnectorAuthResult(
            ok=False,
            auth_state=str(connection.get("auth_state") or "ready"),
            error="Этот тип подключения не требует пошаговой авторизации.",
        )
