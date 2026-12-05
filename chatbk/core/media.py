"""Content-addressed deduplicated media storage and Windows-safe filesystem paths."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import BinaryIO

CHUNK_SIZE = 65536
WINDOWS_LONG_PATH_THRESHOLD = 240
_EXT_SAFE_RE = re.compile(r"[^a-z0-9]+")


def safe_fs_path(path: Path) -> Path:
    """Return a filesystem-safe Path, adding the Windows extended-length prefix when needed.

    Preserves Cyrillic characters, Unicode symbols, and spaces cleanly.
    """
    p = Path(path)
    if os.name != "nt":
        return p

    raw = os.fspath(p)
    if raw.startswith("\\\\?\\"):
        return p

    resolved = os.path.abspath(raw)
    if len(resolved) >= WINDOWS_LONG_PATH_THRESHOLD:
        if resolved.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + resolved[2:])
        return Path("\\\\?\\" + resolved)
    return p


def _strip_win_long_prefix(path_str: str) -> str:
    if os.name == "nt":
        if path_str.startswith("\\\\?\\UNC\\"):
            return "\\\\" + path_str[8:]
        if path_str.startswith("\\\\?\\"):
            return path_str[4:]
    return path_str


def _safe_ext(original_filename: str) -> str:
    """Extract a sanitized lowercase extension (including leading dot) or empty string."""
    if not original_filename:
        return ""
    # Strip any query/fragment parts and normalize separators before extracting basename.
    cleaned_name = original_filename.split("?", 1)[0].split("#", 1)[0]
    cleaned_name = cleaned_name.replace("\\", "/")
    basename = cleaned_name.rsplit("/", 1)[-1].strip()
    if "." not in basename or basename.startswith(".") and basename.count(".") == 1:
        return ""
    raw_ext = basename.rsplit(".", 1)[-1].lower()
    alnum = _EXT_SAFE_RE.sub("", raw_ext)[:12]
    return f".{alnum}" if alnum else ""


class MediaStore:
    """Content-addressed local media store backed by SHA-256 sharded subdirectories.

    Layout inside ``media_dir``:
        ``<h[:2]>/<h><safe_ext>``
    """

    def __init__(self, media_dir: Path) -> None:
        raw = _strip_win_long_prefix(os.fspath(Path(media_dir)))
        self.media_dir: Path = Path(os.path.abspath(raw))
        safe_fs_path(self.media_dir).mkdir(parents=True, exist_ok=True)

    def _relpath_for(self, content_hash: str, original_filename: str) -> tuple[str, Path, Path]:
        ext = _safe_ext(original_filename)
        shard = content_hash[:2]
        filename = f"{content_hash}{ext}"
        stored_relpath = f"{shard}/{filename}"
        shard_dir = self.media_dir / shard
        target_path = shard_dir / filename
        return stored_relpath, shard_dir, target_path

    def save_stream_with_status(
        self,
        stream: BinaryIO,
        original_filename: str,
    ) -> tuple[str, str, int, bool]:
        """Stream data to a temp file, hash SHA-256, and move atomically if not present.

        Returns ``(content_hash, stored_relpath, size_bytes, was_created)``.
        """
        hasher = hashlib.sha256()
        size_bytes = 0
        tmp_path_str: str | None = None
        safe_root = safe_fs_path(self.media_dir)
        safe_root.mkdir(parents=True, exist_ok=True)

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.fspath(safe_root),
                prefix=".tmp_media_",
                suffix=".part",
                delete=False,
            ) as tmp_file:
                tmp_path_str = tmp_file.name
                while True:
                    chunk = stream.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    tmp_file.write(chunk)
                    size_bytes += len(chunk)

            content_hash = hasher.hexdigest()
            stored_relpath, shard_dir, target_path = self._relpath_for(
                content_hash, original_filename
            )
            safe_shard = safe_fs_path(shard_dir)
            safe_target = safe_fs_path(target_path)
            safe_shard.mkdir(parents=True, exist_ok=True)

            if safe_target.exists():
                self._safe_unlink(tmp_path_str)
                tmp_path_str = None
                return content_hash, stored_relpath, size_bytes, False

            try:
                os.replace(tmp_path_str, os.fspath(safe_target))
                tmp_path_str = None
                return content_hash, stored_relpath, size_bytes, True
            except (FileExistsError, PermissionError):
                # Another thread/process may have stored the identical hash concurrently.
                if safe_target.exists():
                    self._safe_unlink(tmp_path_str)
                    tmp_path_str = None
                    return content_hash, stored_relpath, size_bytes, False
                raise
        finally:
            if tmp_path_str is not None:
                self._safe_unlink(tmp_path_str)

    def save_stream(
        self,
        stream: BinaryIO,
        original_filename: str,
    ) -> tuple[str, str, int]:
        """Save binary stream into content-addressed storage.

        Returns ``(content_hash, stored_relpath, size_bytes)``.
        """
        content_hash, stored_relpath, size_bytes, _ = self.save_stream_with_status(
            stream, original_filename
        )
        return content_hash, stored_relpath, size_bytes

    def save_bytes_with_status(
        self,
        data: bytes,
        original_filename: str,
    ) -> tuple[str, str, int, bool]:
        """Save in-memory bytes without writing a temp file if the hash already exists.

        Returns ``(content_hash, stored_relpath, size_bytes, was_created)``.
        """
        content_hash = hashlib.sha256(data).hexdigest()
        size_bytes = len(data)
        stored_relpath, shard_dir, target_path = self._relpath_for(
            content_hash, original_filename
        )
        safe_shard = safe_fs_path(shard_dir)
        safe_target = safe_fs_path(target_path)

        if safe_target.exists():
            return content_hash, stored_relpath, size_bytes, False

        safe_root = safe_fs_path(self.media_dir)
        safe_root.mkdir(parents=True, exist_ok=True)
        safe_shard.mkdir(parents=True, exist_ok=True)

        tmp_path_str: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.fspath(safe_root),
                prefix=".tmp_media_",
                suffix=".part",
                delete=False,
            ) as tmp_file:
                tmp_path_str = tmp_file.name
                tmp_file.write(data)

            if safe_target.exists():
                self._safe_unlink(tmp_path_str)
                tmp_path_str = None
                return content_hash, stored_relpath, size_bytes, False

            try:
                os.replace(tmp_path_str, os.fspath(safe_target))
                tmp_path_str = None
                return content_hash, stored_relpath, size_bytes, True
            except (FileExistsError, PermissionError):
                if safe_target.exists():
                    self._safe_unlink(tmp_path_str)
                    tmp_path_str = None
                    return content_hash, stored_relpath, size_bytes, False
                raise
        finally:
            if tmp_path_str is not None:
                self._safe_unlink(tmp_path_str)

    def save_bytes(self, data: bytes, original_filename: str) -> tuple[str, str, int]:
        """Save bytes into content-addressed storage.

        Returns ``(content_hash, stored_relpath, size_bytes)``.
        """
        content_hash, stored_relpath, size_bytes, _ = self.save_bytes_with_status(
            data, original_filename
        )
        return content_hash, stored_relpath, size_bytes

    def resolve_path(self, stored_relpath: str) -> Path:
        """Safely resolve a stored relative path inside ``media_dir``.

        Raises ``ValueError`` for absolute paths, drive prefixes, null bytes, or ``..`` traversal.
        """
        if not stored_relpath or not isinstance(stored_relpath, str):
            raise ValueError("Пустой путь к медиафайлу.")
        if "\x00" in stored_relpath:
            raise ValueError("Недопустимый символ в пути к медиафайлу.")

        normalized = stored_relpath.replace("\\", "/")
        if normalized.startswith("/") or normalized.startswith("~"):
            raise ValueError(f"Абсолютный путь к медиафайлу запрещён: {stored_relpath!r}")

        # Reject Windows drive letters like C:foo or UNC-like segments.
        first_part = normalized.split("/", 1)[0]
        if ":" in first_part:
            raise ValueError(f"Недопустимый префикс диска в пути: {stored_relpath!r}")

        parts = [part for part in normalized.split("/") if part and part != "."]
        if not parts or any(part == ".." for part in parts):
            raise ValueError(f"Недопустимый обход каталогов в пути: {stored_relpath!r}")

        candidate = Path(os.path.abspath(os.path.join(os.fspath(self.media_dir), *parts)))
        if candidate == self.media_dir or not candidate.is_relative_to(self.media_dir):
            raise ValueError(f"Путь выходит за пределы хранилища медиа: {stored_relpath!r}")

        return safe_fs_path(candidate)

    @staticmethod
    def _safe_unlink(path_str: str) -> None:
        try:
            os.unlink(path_str)
        except OSError:
            pass
