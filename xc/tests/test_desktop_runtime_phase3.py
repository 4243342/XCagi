"""desktop_runtime queue 单测。"""

from __future__ import annotations

from app.desktop_runtime.queue import submit_background


def test_submit_background_runs_func():
    done = {"ok": False}

    def job():
        done["ok"] = True

    fut = submit_background(job)
    fut.result(timeout=5)
    assert done["ok"] is True
