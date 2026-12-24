"""app/utils/decorators 单测：无优化组件时的直通路径 + retry/circuit_breaker。"""

from __future__ import annotations

import pytest


def test_combined_policy_replacement_remains_lazy(monkeypatch):
    from app.utils import decorators

    decorate = decorators.combined_optimization(retry_times=2)
    calls = []

    def replacement_retry(**options):
        calls.append(options)
        return lambda fn: lambda: ("replacement", fn())

    monkeypatch.setattr(decorators, "retry", replacement_retry)
    assert decorate(lambda: "value")() == ("replacement", "value")
    assert calls == [{"max_retries": 2}]


