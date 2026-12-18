import datetime as dt
from decimal import Decimal

from shapely.geometry import Point

from agents._common import canonical_json, content_hash


def test_sorted_keys_no_whitespace():
    assert canonical_json({"b": 1, "a": [1, 2]}) == '{"a":[1,2],"b":1}'


def test_volatile_fields_excluded_at_every_level():
    a = {"x": 1, "fetched_at": "2026-01-01", "nested": {"etag": "abc", "y": 2}}
    b = {"x": 1, "fetched_at": "2027-01-01", "nested": {"etag": "zzz", "y": 2}}
    assert content_hash(a) == content_hash(b)
    assert "fetched_at" not in canonical_json(a)


def test_float_normalisation():
    assert canonical_json({"v": 1.0}) == canonical_json({"v": 1})
    assert canonical_json({"v": 0.1 + 0.2}) == canonical_json({"v": 0.3})
    assert canonical_json({"v": Decimal("2.50")}) == canonical_json({"v": 2.5})
    assert canonical_json({"v": float("nan")}) == '{"v":null}'


def test_timestamps_to_utc_z():
    bst = dt.timezone(dt.timedelta(hours=1))
    a = {"t": dt.datetime(2026, 6, 1, 13, 0, tzinfo=bst)}
    b = {"t": dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)}
    assert content_hash(a) == content_hash(b)
    assert canonical_json(b) == '{"t":"2026-06-01T12:00:00Z"}'
    assert canonical_json({"d": dt.date(2026, 1, 2)}) == '{"d":"2026-01-02"}'


def test_geometry_hash_ignores_float_noise():
    assert content_hash({"g": Point(1.0000000000001, 2)}) == content_hash({"g": Point(1, 2)})
    assert content_hash({"g": Point(1.001, 2)}) != content_hash({"g": Point(1, 2)})


def test_real_changes_change_hash():
    assert content_hash({"a": 1}) != content_hash({"a": 2})
