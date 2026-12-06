"""Background auto-sync and vault backup scheduler with per-target locking and backoff."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from typing import Any, Mapping

from chatbk.connectors import get_connector, serialize_connection_dto
from chatbk.connectors.base import HttpClient
from chatbk.core.db import ArchiveDB
from chatbk.core.media import MediaStore
from chatbk.core.secrets import SecretStore
from chatbk.sync.vault import VaultBackupManager


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _compute_next_run_iso(
    schedule_minutes: int,
    *,
    consecutive_failures: int = 0,
    now: datetime | None = None,
) -> str | None:
    sched = max(0, int(schedule_minutes))
    if sched <= 0:
        return None
    base_now = now or _utc_now()
    if consecutive_failures > 0:
        exp = min(int(consecutive_failures), 10)
        delay_min = min(sched * (2**exp), 1440)
    else:
        delay_min = sched
    return (base_now + timedelta(minutes=delay_min)).isoformat()


class SyncScheduler:
    """Manages periodic and manual execution of live connectors and local vault backups."""

    def __init__(
        self,
        db: ArchiveDB,
        media_store: MediaStore,
        secret_store: SecretStore,
        data_dir: Path,
        *,
        http_client: HttpClient | None = None,
        poll_interval_sec: float = 15.0,
        max_workers: int = 2,
    ) -> None:
        self.db = db
        self.media_store = media_store
        self.secret_store = secret_store
        self.data_dir = Path(data_dir)
        self.http_client = http_client
        self.vault_manager = VaultBackupManager(db, self.data_dir)

        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._max_workers = max(1, int(max_workers))
        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused = False
        self._started = False
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None

        self._active_conn_runs: dict[int, int] = {}  # connection_id -> sync_run_id
        self._active_vault_runs: dict[int, int] = {}  # vault_target_id -> vault_run_id
        self._futures: set[Future[Any]] = set()
        self._idle_cond = threading.Condition(self._state_lock)

    def _ensure_executor_locked(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="chatbk-sync",
            )
        return self._executor

    def start(self) -> None:
        """Start the single daemon scheduler thread (idempotent)."""
        with self._state_lock:
            if self._started:
                return
            self._stop_event.clear()
            self._ensure_executor_locked()
            self._thread = threading.Thread(
                target=self._loop,
                name="chatbk-scheduler",
                daemon=True,
            )
            self._started = True
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal stop, join the scheduler thread, and shut down the worker pool cleanly."""
        with self._state_lock:
            self._stop_event.set()
            thread = self._thread
            executor = self._executor
            self._thread = None
            self._executor = None
            self._started = False
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    def pause(self) -> None:
        with self._state_lock:
            self._paused = True

    def resume(self) -> None:
        with self._state_lock:
            self._paused = False

    def is_paused(self) -> bool:
        with self._state_lock:
            return self._paused

    def is_connection_running(self, connection_id: int) -> bool:
        with self._state_lock:
            return int(connection_id) in self._active_conn_runs

    def is_vault_running(self, target_id: int) -> bool:
        with self._state_lock:
            return int(target_id) in self._active_vault_runs

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until all currently submitted sync/vault jobs finish (returns True if idle)."""
        deadline = _utc_now().timestamp() + max(0.0, float(timeout))
        with self._idle_cond:
            while self._active_conn_runs or self._active_vault_runs or self._futures:
                remaining = deadline - _utc_now().timestamp()
                if remaining <= 0:
                    return False
                self._idle_cond.wait(timeout=min(0.2, remaining))
            return True

    def get_status(self) -> dict[str, Any]:
        """Return scheduler & connection summary matching SyncOverviewSummary and ConnectionsResponse."""
        with self._state_lock:
            paused = self._paused
            running = self._started
            active_conn_ids = sorted(self._active_conn_runs.keys())
            active_vault_ids = sorted(self._active_vault_runs.keys())

        all_conns = self.db.list_connections()
        enabled_conns = [c for c in all_conns if c.get("enabled")]
        err_conns = [c for c in enabled_conns if c.get("last_error")]
        next_candidates = [
            str(c["next_run_at"])
            for c in enabled_conns
            if c.get("next_run_at")
        ]
        next_run_at = min(next_candidates) if next_candidates else None
        last_sync_candidates = [
            str(c["last_success_at"])
            for c in all_conns
            if c.get("last_success_at")
        ]
        last_sync_at = max(last_sync_candidates) if last_sync_candidates else None
        active_runs = len(active_conn_ids) + len(active_vault_ids)

        return {
            "running": running,
            "paused": paused,
            "active_runs": active_runs,
            "active_connection_ids": active_conn_ids,
            "active_vault_ids": active_vault_ids,
            "active_connections": len(enabled_conns),
            "enabled_connections": len(enabled_conns),
            "error_connections": len(err_conns),
            "last_sync_at": last_sync_at,
            "next_run_at": next_run_at,
            "secret_backend": self.secret_store.backend_name(),
        }

    def list_connections_dto(self, *, base_url: str = "") -> list[dict[str, Any]]:
        rows = self.db.list_connections()
        with self._state_lock:
            active_set = set(self._active_conn_runs.keys())
        return [
            serialize_connection_dto(
                row,
                self.secret_store,
                is_running=int(row["id"]) in active_set,
                base_url=base_url,
            )
            for row in rows
        ]

    def get_connection_dto(self, connection_id: int, *, base_url: str = "") -> dict[str, Any] | None:
        row = self.db.get_connection(connection_id)
        if row is None:
            return None
        return serialize_connection_dto(
            row,
            self.secret_store,
            is_running=self.is_connection_running(int(row["id"])),
            base_url=base_url,
        )

    def list_vault_targets_dto(self) -> list[dict[str, Any]]:
        targets = self.db.list_vault_targets()
        with self._state_lock:
            active_set = set(self._active_vault_runs.keys())
        out: list[dict[str, Any]] = []
        for t in targets:
            item = dict(t)
            item["is_running"] = int(t["id"]) in active_set
            out.append(item)
        return out

    def _track_future(self, fut: Future[Any]) -> None:
        with self._state_lock:
            self._futures.add(fut)

        def _on_done(done_fut: Future[Any]) -> None:
            with self._idle_cond:
                self._futures.discard(done_fut)
                self._idle_cond.notify_all()

        fut.add_done_callback(_on_done)

    def _execute_connection_job(self, connection_id: int, run_id: int) -> dict[str, Any]:
        try:
            conn = self.db.get_connection(connection_id)
            if conn is None:
                self.db.finish_sync_run(run_id, status="error", error_message="Подключение удалено.")
                return {"ok": False, "run_id": run_id, "status": "error"}

            connector = get_connector(str(conn["connector_type"]))
            secrets = self.secret_store.get_secret(conn.get("secret_ref")) or {}
            sync_res = connector.sync(
                self.db,
                self.media_store,
                conn,
                secrets,
                sync_run_id=run_id,
                data_dir=self.data_dir,
                http_client=self.http_client,
                cancel_event=self._stop_event,
            )

            is_ok = sync_res.status in ("success", "partial")
            next_failures = 0 if is_ok else int(conn.get("consecutive_failures") or 0) + 1
            next_run_at = _compute_next_run_iso(
                int(conn.get("schedule_minutes") or 0),
                consecutive_failures=next_failures,
            )
            details = dict(sync_res.details)
            if sync_res.updated_messages:
                details["updated_messages"] = sync_res.updated_messages

            self.db.finish_sync_run(
                run_id,
                status=sync_res.status,
                chats_touched=sync_res.chats_touched,
                added_messages=sync_res.added_messages,
                skipped_duplicates=sync_res.skipped_duplicates,
                media_saved=sync_res.media_saved,
                error_message=sync_res.error_message,
                details=details,
            )
            self.db.record_connection_result(
                connection_id,
                status=sync_res.status,
                added_messages=sync_res.added_messages,
                error=sync_res.error_message,
                next_run_at=next_run_at,
                cursor=sync_res.new_cursor,
            )
            return {
                "ok": is_ok,
                "run_id": run_id,
                "connection_id": connection_id,
                "status": sync_res.status,
                "chats_touched": sync_res.chats_touched,
                "added_messages": sync_res.added_messages,
                "updated_messages": sync_res.updated_messages,
                "skipped_duplicates": sync_res.skipped_duplicates,
                "media_saved": sync_res.media_saved,
                "error_message": sync_res.error_message,
            }
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            conn = self.db.get_connection(connection_id)
            next_run_at = None
            if conn is not None:
                next_failures = int(conn.get("consecutive_failures") or 0) + 1
                next_run_at = _compute_next_run_iso(
                    int(conn.get("schedule_minutes") or 0),
                    consecutive_failures=next_failures,
                )
            self.db.finish_sync_run(run_id, status="error", error_message=err_msg)
            self.db.record_connection_result(
                connection_id,
                status="error",
                error=err_msg,
                next_run_at=next_run_at,
            )
            return {
                "ok": False,
                "run_id": run_id,
                "connection_id": connection_id,
                "status": "error",
                "error_message": err_msg,
            }
        finally:
            with self._idle_cond:
                self._active_conn_runs.pop(connection_id, None)
                self._idle_cond.notify_all()

    def trigger_connection(self, connection_id: int, trigger: str = "manual") -> int:
        """Create a ``sync_runs`` row immediately and submit background execution; returns ``run_id``."""
        cid = int(connection_id)
        conn = self.db.get_connection(cid)
        if conn is None:
            raise ValueError(f"Подключение с ID {cid} не найдено.")

        with self._state_lock:
            existing_run = self._active_conn_runs.get(cid)
            if existing_run is not None:
                return existing_run
            run_id = self.db.create_sync_run(cid, trigger=trigger)
            self._active_conn_runs[cid] = run_id
            executor = self._ensure_executor_locked()
            fut = executor.submit(self._execute_connection_job, cid, run_id)
            self._track_future(fut)
            return run_id

    def run_connection_now(self, connection_id: int, trigger: str = "manual") -> dict[str, Any]:
        """Execute one connection sync synchronously on the calling thread."""
        cid = int(connection_id)
        conn = self.db.get_connection(cid)
        if conn is None:
            raise ValueError(f"Подключение с ID {cid} не найдено.")
        with self._state_lock:
            if cid in self._active_conn_runs:
                raise RuntimeError("Синхронизация этого подключения уже выполняется.")
            run_id = self.db.create_sync_run(cid, trigger=trigger)
            self._active_conn_runs[cid] = run_id
        return self._execute_connection_job(cid, run_id)

    def trigger_all_enabled(self) -> list[int]:
        """Trigger manual sync for every enabled connection and return their ``run_id`` list."""
        enabled = self.db.list_connections(enabled_only=True)
        run_ids: list[int] = []
        for conn in enabled:
            run_ids.append(self.trigger_connection(int(conn["id"]), trigger="manual"))
        return run_ids

    def _execute_vault_job(self, target_id: int, run_id: int) -> dict[str, Any]:
        try:
            return self.vault_manager.run_backup(target_id, run_id=run_id)
        finally:
            with self._idle_cond:
                self._active_vault_runs.pop(target_id, None)
                self._idle_cond.notify_all()

    def trigger_vault_target(self, target_id: int) -> int:
        """Create a ``vault_runs`` row immediately and submit background vault backup; returns ``run_id``."""
        tid = int(target_id)
        target = self.db.get_vault_target(tid)
        if target is None:
            raise ValueError(f"Хранилище копий с ID {tid} не найдено.")

        with self._state_lock:
            existing_run = self._active_vault_runs.get(tid)
            if existing_run is not None:
                return existing_run
            run_id = self.db.create_vault_run(tid)
            self._active_vault_runs[tid] = run_id
            executor = self._ensure_executor_locked()
            fut = executor.submit(self._execute_vault_job, tid, run_id)
            self._track_future(fut)
            return run_id

    def run_vault_now(self, target_id: int) -> dict[str, Any]:
        """Execute one vault backup synchronously on the calling thread."""
        tid = int(target_id)
        target = self.db.get_vault_target(tid)
        if target is None:
            raise ValueError(f"Хранилище копий с ID {tid} не найдено.")
        with self._state_lock:
            if tid in self._active_vault_runs:
                raise RuntimeError("Резервное копирование этого хранилища уже выполняется.")
            run_id = self.db.create_vault_run(tid)
            self._active_vault_runs[tid] = run_id
        return self._execute_vault_job(tid, run_id)

    def test_connection(self, connection_id: int) -> dict[str, Any]:
        """Run the connector's ``test_connection`` check and return serialized result dict."""
        conn = self.db.get_connection(connection_id)
        if conn is None:
            return {"ok": False, "error": f"Подключение с ID {connection_id} не найдено."}
        try:
            connector = get_connector(str(conn["connector_type"]))
            secrets = self.secret_store.get_secret(conn.get("secret_ref")) or {}
            res = connector.test_connection(
                conn.get("config") or {},
                secrets,
                data_dir=self.data_dir,
                http_client=self.http_client,
            )
            return res.to_dict()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def auth_connection(self, connection_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run one interactive auth step (e.g. Telegram MTProto phone -> code -> 2FA)."""
        conn = self.db.get_connection(connection_id)
        if conn is None:
            return {
                "ok": False,
                "auth_state": "error",
                "error": f"Подключение с ID {connection_id} не найдено.",
            }
        try:
            connector = get_connector(str(conn["connector_type"]))
            secrets = self.secret_store.get_secret(conn.get("secret_ref")) or {}
            res = connector.auth_step(
                conn,
                secrets,
                payload or {},
                data_dir=self.data_dir,
                secret_store=self.secret_store,
            )
            if res.auth_state:
                self.db.update_connection(int(conn["id"]), auth_state=res.auth_state)
            return res.to_dict()
        except Exception as exc:
            return {
                "ok": False,
                "auth_state": str(conn.get("auth_state") or "error"),
                "error": str(exc),
            }

    def _tick_once(self) -> None:
        with self._state_lock:
            if self._paused or self._stop_event.is_set():
                return

        now = _utc_now()

        # Check scheduled connections (zero I/O if none enabled).
        enabled_conns = self.db.list_connections(enabled_only=True)
        for conn in enabled_conns:
            sched = int(conn.get("schedule_minutes") or 0)
            if sched <= 0:
                continue
            cid = int(conn["id"])
            if self.is_connection_running(cid):
                continue
            due_dt = _parse_iso_utc(conn.get("next_run_at"))
            if due_dt is None or due_dt <= now:
                try:
                    self.trigger_connection(cid, trigger="schedule")
                except Exception:
                    pass

        # Check scheduled vault targets.
        enabled_targets = self.db.list_vault_targets(enabled_only=True)
        for target in enabled_targets:
            sched = int(target.get("schedule_minutes") or 0)
            if sched <= 0:
                continue
            tid = int(target["id"])
            if self.is_vault_running(tid):
                continue
            due_dt = _parse_iso_utc(target.get("next_run_at"))
            if due_dt is None or due_dt <= now:
                try:
                    self.trigger_vault_target(tid)
                except Exception:
                    pass

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick_once()
            except Exception:
                pass
            self._stop_event.wait(self._poll_interval_sec)
