"""CLI entry point that runs one optimization trial in an isolated subprocess.

Why a subprocess (rather than ``concurrent.futures.ProcessPoolExecutor``):

The Celery worker that runs ``run_optimization_task`` is typically started with
``--pool=gevent`` or ``--pool=eventlet`` on Windows, both of which monkey-patch
the standard library's ``threading`` and ``socket`` modules. That monkey-patch
breaks the OS-thread-based feeder used by ``multiprocessing.Queue``, which is
what ``ProcessPoolExecutor`` uses to push work to children. The symptoms are
``OSError: handle is closed`` from ``multiprocessing.queues._feed`` and
``error return without exception set`` from ``django.setup()`` in the children.

Spawning brand-new Python interpreters via ``subprocess.Popen`` sidesteps the
problem entirely: each child has a clean import state, no monkey-patching, and
communicates with the parent by:

- **stdin** -- a single JSON payload with ``idx``, ``params``, ``ctx``,
  ``base_config`` and the path to a pickled dataframe cache.
- **a result file** -- the trial result JSON, written to a path supplied by
  the parent. The parent reads the file after the subprocess exits.

Real-time ``trial_progress`` / ``new_trades`` events are pushed directly to
the Redis channel layer from inside this script (after ``django.setup``),
so the UI sees identical real-time behaviour to the sequential path.
"""
from __future__ import annotations

import json
import os
import pickle
import sys
import traceback
from pathlib import Path


def main() -> int:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "web_platform.settings")
    try:
        import django
        django.setup()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"django.setup() failed: {exc}\n")
        return 2

    raw = sys.stdin.read()
    if not raw:
        sys.stderr.write("optimization_worker: empty stdin payload\n")
        return 2

    try:
        payload = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"optimization_worker: bad payload: {exc}\n")
        return 2

    idx = int(payload.get("idx", -1))
    params = payload.get("params") or {}
    ctx = payload.get("ctx") or {}
    frames_path = payload.get("frames_path")
    result_path = payload.get("result_path")
    base_config = payload.get("base_config") or {}

    if not result_path:
        sys.stderr.write("optimization_worker: missing result_path\n")
        return 2

    def _write_result(result: dict) -> None:
        try:
            tmp = str(result_path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(result, f, default=str)
            os.replace(tmp, result_path)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"optimization_worker: write result failed: {exc}\n")

    try:
        with open(frames_path, "rb") as f:
            loaded_frames = pickle.load(f)
    except Exception as exc:  # noqa: BLE001
        _write_result({
            "index": idx, "status": "failed", "params": params,
            "error": f"frames load failed: {exc}",
        })
        return 1

    from trading import tasks as t

    t._POOL_FRAMES = loaded_frames
    t._POOL_BASE_CONFIG = base_config

    try:
        result = t._run_one_trial(idx, params, ctx)
    except Exception as exc:  # noqa: BLE001
        result = {
            "index": idx, "status": "failed", "params": params,
            "error": str(exc), "traceback": traceback.format_exc(),
        }

    _write_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
