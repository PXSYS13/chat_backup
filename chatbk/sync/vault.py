"""Local Archive Vault backup manager: WAL-safe SQLite snapshots + incremental media mirror."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from chatbk.core.db import ArchiveDB
from chatbk.core.media import safe_fs_path


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Copy ``src`` to ``dst`` via a same-directory temp file and ``os.replace``."""
    safe_dst = safe_fs_path(dst)
    safe_dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=os.fspath(safe_dst.parent),
            prefix=".tmp_cbk_",
            delete=False,
        ) as out_fp:
            tmp_path = out_fp.name
            with open(safe_fs_path(src), "rb") as in_fp:
                shutil.copyfileobj(in_fp, out_fp, length=256 * 1024)
        os.replace(tmp_path, os.fspath(safe_dst))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_write_json(dst: Path, payload: dict[str, Any]) -> None:
    safe_dst = safe_fs_path(dst)
    safe_dst.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=os.fspath(safe_dst.parent),
            prefix=".tmp_manifest_",
            suffix=".json",
            delete=False,
        ) as fp:
            tmp_path = fp.name
            fp.write(raw)
        os.replace(tmp_path, os.fspath(safe_dst))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.resolve().relative_to(other.resolve())
        return True
    except (ValueError, OSError):
        return False


def _choose_snapshot_path(snapshots_dir: Path, now: datetime) -> Path:
    stem = f"archive_{now.strftime('%Y%m%d_%H%M%S')}"
    candidate = snapshots_dir / f"{stem}.db"
    if not safe_fs_path(candidate).exists():
        return candidate
    for idx in range(1, 1000):
        alt = snapshots_dir / f"{stem}_{idx:02d}.db"
        if not safe_fs_path(alt).exists():
            return alt
    return snapshots_dir / f"{stem}_{int(now.timestamp() * 1000)}.db"


class VaultBackupManager:
    """Performs WAL-safe SQLite backups, snapshot rotation, and incremental media mirroring."""

    def __init__(self, db: ArchiveDB, data_dir: Path) -> None:
        self.db = db
        self.data_dir = Path(data_dir)

    def _mirror_media(self, dest_media_dir: Path) -> tuple[int, int]:
        """Incrementally mirror ``<data_dir>/media`` into ``dest_media_dir``."""
        src_media_dir = safe_fs_path(self.data_dir / "media")
        if not src_media_dir.is_dir():
            return (0, 0)

        copied = 0
        skipped = 0
        dest_root = safe_fs_path(dest_media_dir)
        dest_root.mkdir(parents=True, exist_ok=True)

        for root, dirs, files in os.walk(src_media_dir):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fname in sorted(files):
                if fname.startswith(".tmp"):
                    continue
                src_file = Path(root) / fname
                try:
                    src_stat = src_file.stat()
                except OSError:
                    continue
                rel = os.path.relpath(src_file, src_media_dir)
                dst_file = dest_media_dir / rel
                safe_dst = safe_fs_path(dst_file)
                try:
                    if safe_dst.is_file() and safe_dst.stat().st_size == src_stat.st_size:
                        skipped += 1
                        continue
                except OSError:
                    pass
                _atomic_copy_file(src_file, dst_file)
                copied += 1

        return (copied, skipped)

    @staticmethod
    def _rotate_snapshots(snapshots_dir: Path, keep_snapshots: int) -> list[dict[str, Any]]:
        safe_dir = safe_fs_path(snapshots_dir)
        keep = max(1, int(keep_snapshots))
        entries: list[tuple[int, str, Path, int]] = []
        if safe_dir.is_dir():
            for child in safe_dir.iterdir():
                if child.is_file() and child.name.startswith("archive_") and child.suffix.lower() == ".db":
                    try:
                        st = child.stat()
                    except OSError:
                        continue
                    entries.append((int(st.st_mtime_ns), child.name, child, int(st.st_size)))

        # Keep newest snapshots first (tie-break by filename descending).
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _mt, _name, path_obj, _sz in entries[keep:]:
            try:
                path_obj.unlink()
            except OSError:
                pass

        return [
            {"filename": name, "size_bytes": sz}
            for _mt, name, _p, sz in entries[:keep]
        ]

    def run_backup(self, target_id: int, *, run_id: int | None = None) -> dict[str, Any]:
        """Execute a full vault backup run and record results in ``vault_runs`` / ``vault_targets``."""
        target = self.db.get_vault_target(target_id)
        if target is None:
            raise ValueError(f"Целевое хранилище копий с ID {target_id} не найдено.")

        eff_run_id = run_id if run_id is not None else self.db.create_vault_run(int(target["id"]))
        schedule_minutes = int(target.get("schedule_minutes") or 0)
        now = _utc_now()
        next_run_at = (
            (now + timedelta(minutes=schedule_minutes)).isoformat()
            if schedule_minutes > 0
            else None
        )

        try:
            dest_dir = Path(str(target["dest_dir"]).strip())
            if _is_relative_to(dest_dir, self.data_dir):
                raise ValueError(
                    "Папка резервной копии не может находиться внутри рабочей папки базы Чат БК."
                )

            snapshots_dir = dest_dir / "snapshots"
            safe_fs_path(snapshots_dir).mkdir(parents=True, exist_ok=True)

            snapshot_path = _choose_snapshot_path(snapshots_dir, now)
            db_bytes = self.db.backup_to_file(snapshot_path)
            _atomic_copy_file(snapshot_path, dest_dir / "archive_latest.db")

            remaining_snapshots = self._rotate_snapshots(
                snapshots_dir, int(target.get("keep_snapshots") or 5)
            )

            media_copied = 0
            media_skipped = 0
            if bool(target.get("include_media", True)):
                media_copied, media_skipped = self._mirror_media(dest_dir / "media")

            manifest = {
                "version": 1,
                "updated_at": now.isoformat(),
                "schema_version": self.db.schema_version(),
                "target_name": target["name"],
                "latest_snapshot": snapshot_path.name,
                "db_bytes": db_bytes,
                "include_media": bool(target.get("include_media", True)),
                "media_files_copied": media_copied,
                "media_files_skipped": media_skipped,
                "overview_stats": self.db.get_overview_stats(),
                "snapshots": remaining_snapshots,
            }
            _atomic_write_json(dest_dir / "vault_manifest.json", manifest)

            self.db.finish_vault_run(
                eff_run_id,
                status="success",
                snapshot_path=str(snapshot_path),
                db_bytes=db_bytes,
                media_files_copied=media_copied,
                media_files_skipped=media_skipped,
                error_message=None,
                next_run_at=next_run_at,
            )
            return {
                "ok": True,
                "run_id": eff_run_id,
                "target_id": int(target["id"]),
                "status": "success",
                "snapshot_path": str(snapshot_path),
                "db_bytes": db_bytes,
                "media_files_copied": media_copied,
                "media_files_skipped": media_skipped,
            }
        except Exception as exc:
            err_text = str(exc) or exc.__class__.__name__
            self.db.finish_vault_run(
                eff_run_id,
                status="error",
                error_message=err_text,
                next_run_at=next_run_at,
            )
            return {
                "ok": False,
                "run_id": eff_run_id,
                "target_id": int(target["id"]),
                "status": "error",
                "error_message": err_text,
            }
