"""Regression controls for numeric overflow in the original learning eligibility gate."""

import json
import time

import pytest

from app.infrastructure.neuro_learning import logged_propensity, valid_features
from app.neuro_bus.routing.evaluation_metrics import _eligible_sample


def _row():
    return {
        "eligible": True,
        "purpose": "routing",
        "success": True,
        "action": "reflex",
        "features": [0.0] * 16,
        "reward": 1.0,
        "ts": time.time(),
        "extra": {"behavior_probabilities": [0.5, 0.25, 0.25]},
    }


@pytest.mark.parametrize("field", ["features", "probability", "reward", "ts"])
@pytest.mark.parametrize(
    "bad",
    [10**400, -(10**400), float("inf"), float("nan"), True, "1"],
    ids=["huge-positive", "huge-negative", "infinity", "nan", "boolean", "string"],
)
def test_invalid_sample(field, bad):
    sample = _row()
    if field == "features":
        sample["features"][0] = bad
    elif field == "probability":
        sample["extra"]["behavior_probabilities"][0] = bad
    else:
        sample[field] = bad
    sample = json.loads(json.dumps(sample))
    assert _eligible_sample(sample) is False


def test_valid_sample():
    sample = _row()
    assert valid_features(sample["features"])
    assert logged_propensity(sample) == 0.5
    assert _eligible_sample(sample) is True


def test_zero_probability_not_invented():
    sample = _row()
    sample["extra"]["behavior_probabilities"] = [0, 0.5, 0.5]
    assert logged_propensity(sample) is None
    assert not _eligible_sample(sample)
