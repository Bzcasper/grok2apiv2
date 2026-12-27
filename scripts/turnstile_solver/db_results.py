"""Small JSON result store used by the standalone and Modal solvers.

When ``MODAL_DATA_DIR`` points at a mounted Volume, every mutation is written
atomically and invokes the commit callback installed by the Modal entrypoint.
"""
from __future__ import annotations

import inspect
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

RESULTS_FILENAME = "solver-results.json"
results_db: dict[str, Any] = {}
_lock = threading.RLock()
_commit_callback: Callable[[], Any] | None = None


def set_commit_callback(callback: Callable[[], Any] | None) -> None:
    """Install the Modal Volume commit callback (kept optional for local use)."""
    global _commit_callback
    _commit_callback = callback


def _data_dir() -> str:
    data_dir = os.getenv("MODAL_DATA_DIR") or os.path.join(os.getcwd(), ".modal-data")
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def _results_path() -> str:
    return os.path.join(_data_dir(), RESULTS_FILENAME)


def _load_store() -> dict[str, Any]:
    global results_db
    path = _results_path()
    with _lock:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle) or {}
                if isinstance(loaded, dict):
                    results_db = loaded
                    return results_db
            except (OSError, json.JSONDecodeError):
                pass
        results_db = {}
        return results_db


async def _commit() -> None:
    if _commit_callback is None:
        return
    result = _commit_callback()
    if inspect.isawaitable(result):
        await result


async def commit_volume() -> None:
    """Commit non-result artifacts (for example the Camoufox profile base)."""
    await _commit()


def _write_store(data: dict[str, Any]) -> None:
    global results_db
    directory = _data_dir()
    fd, temp_path = tempfile.mkstemp(prefix="solver-results-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, _results_path())
        results_db = data
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


async def init_db() -> None:
    with _lock:
        _load_store()
        _write_store(results_db)
    await _commit()
    print("[system] result database initialized (volume-backed)")


async def save_result(task_id: str, task_type: str, data: Any) -> None:
    del task_type  # retained for the established solver contract
    with _lock:
        store = dict(_load_store())
        if isinstance(data, dict) and "createTime" not in data:
            data = {**data, "createTime": int(time.time())}
        store[task_id] = data
        _write_store(store)
    await _commit()


async def load_result(task_id: str) -> Any:
    with _lock:
        return _load_store().get(task_id)


async def cleanup_old_results(days_old: int = 7) -> int:
    cutoff = time.time() - (days_old * 86400)
    with _lock:
        store = dict(_load_store())
        kept = {
            task_id: result
            for task_id, result in store.items()
            if not isinstance(result, dict) or float(result.get("createTime", time.time())) >= cutoff
        }
        deleted = len(store) - len(kept)
        if deleted:
            _write_store(kept)
    # This is also the required periodic Volume commit, even with no deletions.
    await _commit()
    return deleted
