from concurrent.futures import ThreadPoolExecutor, wait
from threading import Barrier, BoundedSemaphore, Event
from time import monotonic

import pytest

from app.application.dataset_rag import automatic_recall as recall
from app.application.dataset_rag.repository import _dataset_lock_budget
from app.application.tool_execution_deadline import invocation_deadline, remaining_invocation_seconds
from app.domain.app_pure.dataset_rag_queue import DatasetStateLock


@pytest.fixture
def query_pool(monkeypatch):
    with ThreadPoolExecutor(max_workers=4) as executor:
        monkeypatch.setattr(recall, "DATASET_QUERY_POOL", executor)
        monkeypatch.setattr(recall, "_DATASET_QUERY_SLOTS", BoundedSemaphore(20))
        yield executor


def test_cancelled_work_stays_charged_until_dequeued(query_pool):
    ready, gate = Barrier(5), Event()

    def hold():
        ready.wait(timeout=5)
        gate.wait(timeout=10)

    running = [recall.submit_dataset_query(hold) for _ in range(4)]
    ready.wait(timeout=5)
    invoked = []
    try:

        def wave(_):
            futures = [recall.submit_dataset_query(invoked.append, 1) for _ in range(16)]
            done, pending = wait(futures, timeout=0.01)
            for f in done:
                with pytest.raises(TimeoutError):
                    f.result()
            for f in pending:
                assert f.cancel()

        for count in (1, 8, 16, 100):
            with ThreadPoolExecutor(max_workers=min(count, 16)) as callers:
                list(callers.map(wave, range(count)))
            assert query_pool._work_queue.qsize() == 16
    finally:
        gate.set()
    wait(running, timeout=5)
    query_pool.shutdown(wait=True)
    assert invoked == []
    assert all(recall._DATASET_QUERY_SLOTS.acquire(blocking=False) for _ in range(20))
    assert not recall._DATASET_QUERY_SLOTS.acquire(blocking=False)


def test_expired_work_never_runs_and_pool_recovers(query_pool, monkeypatch):
    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 0.1)
    ready, gate = Barrier(5), Event()

    def hold():
        ready.wait(timeout=5)
        gate.wait(timeout=10)

    running = [recall.submit_dataset_query(hold) for _ in range(4)]
    ready.wait(timeout=5)
    invoked = []
    try:
        late = recall.submit_dataset_query(invoked.append, 1)
        assert not wait([late], timeout=0.2).done
    finally:
        gate.set()
    with pytest.raises(TimeoutError):
        late.result(timeout=5)
    wait(running, timeout=5)
    assert invoked == []
    assert recall.submit_dataset_query(lambda: 42).result(timeout=5) == 42


def test_failed_query_releases_slot_and_preserves_exception(query_pool):
    def fail():
        raise ValueError("query failed")

    with pytest.raises(ValueError, match="query failed"):
        recall.submit_dataset_query(fail).result(timeout=5)
    assert recall.submit_dataset_query(lambda: 42).result(timeout=5) == 42


def test_executor_submission_failure_releases_slot(query_pool):
    query_pool.shutdown()
    for _ in range(25):
        with pytest.raises(RuntimeError):
            recall.submit_dataset_query(lambda: None)
    assert all(recall._DATASET_QUERY_SLOTS.acquire(blocking=False) for _ in range(20))

@pytest.mark.parametrize("parent_seconds", [None, 1.0, 10.0])
def test_query_worker_inherits_bounded_deadline(query_pool, parent_seconds):
    def observe():
        return remaining_invocation_seconds(float("inf"))

    if parent_seconds is None:
        remaining = recall.submit_dataset_query(observe).result(timeout=5)
    else:
        with invocation_deadline(monotonic() + parent_seconds):
            remaining = recall.submit_dataset_query(observe).result(timeout=5)
    assert 0 < remaining <= min(parent_seconds or 4.0, 4.0)
    assert query_pool.submit(observe).result(timeout=5) == float("inf")


def test_expired_parent_never_dispatches(query_pool):
    invoked = []
    with invocation_deadline(monotonic() - 1):
        future = recall.submit_dataset_query(invoked.append, 1)
        with pytest.raises(TimeoutError):
            future.result(timeout=5)
    assert invoked == []
    assert recall.submit_dataset_query(lambda: 42).result(timeout=5) == 42


def test_queued_query_respects_shorter_parent(query_pool):
    ready, gate = Barrier(5), Event()

    def hold():
        ready.wait(timeout=5)
        gate.wait(timeout=10)

    running = [recall.submit_dataset_query(hold) for _ in range(4)]
    ready.wait(timeout=5)
    invoked = []
    try:
        with invocation_deadline(monotonic() + 0.1):
            late = recall.submit_dataset_query(invoked.append, 1)
        assert not wait([late], timeout=0.2).done
    finally:
        gate.set()
        wait(running, timeout=5)
    with pytest.raises(TimeoutError):
        late.result(timeout=5)
    assert invoked == []
    assert recall.submit_dataset_query(lambda: 42).result(timeout=5) == 42


def test_worker_repository_lock_wait_is_bounded(query_pool, monkeypatch, tmp_path):
    monkeypatch.setattr(recall, "_QUERY_TIMEOUT_SECONDS", 0.1)

    class Repository:
        storage_path = tmp_path / "state.json"

        def _load_persisted_state(self):
            pass

    repository = Repository()
    lock = DatasetStateLock(repository, lock_budget=_dataset_lock_budget)
    entered = Event()

    def read():
        entered.set()
        with lock:
            return 42

    with lock:
        future = recall.submit_dataset_query(read)
        assert entered.wait(timeout=1)
        assert wait([future], timeout=1).done
        with pytest.raises(TimeoutError):
            future.result()
    assert recall.submit_dataset_query(read).result(timeout=5) == 42
