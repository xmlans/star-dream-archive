import pytest

from btrixcloud.sd.storage_models import StorageBackend
from btrixcloud.sd.storage_select import (
    StorageSelectionError,
    choose_stable,
    choose_weighted,
    is_writable,
)

KW = {"high_watermark_percent": 90, "nominal_unlimited_bytes": 1000}


def mk(storage_id, **overrides):
    data = {
        "id": storage_id,
        "name": storage_id,
        "endpointUrl": "https://s3.test/",
        "bucket": storage_id,
        "accessKeyEnc": "x",
        "secretKeyEnc": "y",
    }
    data.update(overrides)
    return StorageBackend(**data)


class SeqRng:
    def __init__(self, *values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


def test_weight_times_remaining():
    a, b = mk("a", weight=10), mk("b", weight=30)  # scores 10000 and 30000
    assert choose_weighted([a, b], "crawl", rng=SeqRng(0.2), **KW) == "a"
    assert choose_weighted([a, b], "crawl", rng=SeqRng(0.3), **KW) == "b"


def test_negative_weight_counts_as_zero():
    # A hand-edited or imported document must not skew the draw.
    a, b = mk("a", weight=-50), mk("b", weight=10)
    for value in (0.0, 0.5, 0.99):
        assert choose_weighted([a, b], "crawl", rng=SeqRng(value), **KW) == "b"


def test_remaining_space_counts():
    a = mk("a", quotaBytes=1000, usedBytes=0)  # 10 * 1000
    b = mk("b", quotaBytes=1000, usedBytes=800)  # 10 * 200
    assert choose_weighted([a, b], "crawl", rng=SeqRng(0.8), **KW) == "a"
    assert choose_weighted([a, b], "crawl", rng=SeqRng(0.9), **KW) == "b"


def test_highest_priority_group_only():
    low, high = mk("low", weight=100), mk("high", priority=5, weight=1)
    for value in (0.0, 0.5, 0.99):
        assert choose_weighted([low, high], "crawl", rng=SeqRng(value), **KW) == "high"


def test_high_watermark():
    full = mk("full", quotaBytes=100, usedBytes=90)
    other = mk("other", priority=-1)
    assert choose_weighted([full, other], "crawl", rng=SeqRng(0.0), **KW) == "other"
    assert choose_weighted([full, other], "small", rng=SeqRng(0.0), **KW) == "full"

    at_quota = mk("q", quotaBytes=100, usedBytes=100)
    with pytest.raises(StorageSelectionError) as info:
        choose_weighted([at_quota], "small", rng=SeqRng(0.0), **KW)
    assert info.value.code == "storage_full"


@pytest.mark.parametrize(
    "overrides",
    [
        {"role": "replica"},
        {"status": "readonly"},
        {"status": "disabled"},
        {"health": "failed"},
    ],
)
def test_excluded_states(overrides):
    with pytest.raises(StorageSelectionError):
        choose_weighted([mk("x", **overrides)], "crawl", rng=SeqRng(0.0), **KW)


def test_degraded_still_writable():
    assert is_writable(mk("d", health="degraded"), "crawl", 90)


def test_stable_choice():
    a = mk("a")  # unlimited -> remaining 1000
    b = mk("b", quotaBytes=5000)  # remaining 5000
    assert choose_stable([a, b], "profile", **KW) == "b"
    assert choose_stable([b, a], "profile", **KW) == "b"
    assert choose_stable([a, b], "profile", prefer="a", **KW) == "a"
    assert choose_stable([a, b], "profile", prefer="gone", **KW) == "b"
    with pytest.raises(StorageSelectionError):
        choose_stable([], "profile", **KW)
