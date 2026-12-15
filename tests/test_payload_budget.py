"""Tests for the payload guard and accounting (#4)."""

from __future__ import annotations

import json

import pytest

from android_automation import payload
from android_automation.models import Model, to_json


from dataclasses import dataclass


@dataclass
class _Sample(Model):
    a: int = 0
    b: str = ""


def _sample() -> _Sample:
    return _Sample(a=1, b="x")


# ── compact serialization ────────────────────────────────────────────────


def test_to_json_is_compact_by_default():
    out = to_json({"found": True, "count": 2, "matches": [{"text": "Coca cola", "x": 1}]})
    assert "\n" not in out
    assert '": "' not in out  # no space after the colon
    assert out == '{"found":true,"count":2,"matches":[{"text":"Coca cola","x":1}]}'


def test_to_json_pretty_is_opt_in():
    out = to_json({"a": 1}, pretty=True)
    assert "\n" in out


def test_to_json_roundtrips_and_keeps_types():
    obj = {"b": None, "i": 3, "f": 1.5, "list": [True, False], "s": "ñ"}
    assert json.loads(to_json(obj)) == obj


def test_compact_is_smaller_than_indented():
    obj = {"matches": [{"text": f"item {i}", "bounds": "[1,2][3,4]", "clickable": True}
                       for i in range(20)]}
    compact = len(to_json(obj).encode())
    pretty = len(to_json(obj, pretty=True).encode())
    assert compact < pretty * 0.8


def test_model_serializes_via_to_json():
    assert json.loads(to_json(_sample())) == {"a": 1, "b": "x"}


# ── cap_text ─────────────────────────────────────────────────────────────


def test_cap_leaves_small_payload_untouched():
    text = "line one\nline two\n"
    res = payload.cap_text(text, limit=1000, tool="x")
    assert res.truncated is False
    assert res.text == text
    assert res.original_bytes == res.kept_bytes


def test_cap_truncates_oversized_payload():
    text = "\n".join(f"line {i}: " + "x" * 40 for i in range(200))
    res = payload.cap_text(text, limit=1000, tool="search_elements")
    assert res.truncated is True
    assert len(res.text.encode()) <= 1000
    assert res.kept_bytes == len(res.text.encode())
    assert res.original_bytes == len(text.encode())
    assert "truncated" in res.text
    assert "search_elements" in res.text


def test_cap_cuts_on_a_line_boundary():
    text = "\n".join(f"row {i}" for i in range(500))
    res = payload.cap_text(text, limit=500, tool="t")
    body = res.text.split("… truncated")[0].rstrip()
    assert body.endswith(tuple(str(i) for i in range(10)))  # complete row, not mid-word
    assert "row 0" in body


def test_cap_never_splits_utf8():
    text = "ñ" * 5000
    res = payload.cap_text(text, limit=300, tool="t")
    # Decoding with errors="ignore" must not leave replacement chars behind.
    assert "\ufffd" not in res.text
    assert res.truncated is True


def test_cap_zero_disables_the_guard():
    text = "y" * 50_000
    res = payload.cap_text(text, limit=0, tool="t")
    assert res.truncated is False and res.text == text


def test_cap_hint_names_the_paging_knob():
    big = "z" * 40_000
    assert "max_scrolls" in payload.cap_text(big, limit=200, tool="get_ui_tree").text
    assert "lines" in payload.cap_text(big, limit=200, tool="search_logcat").text


# ── accounting ───────────────────────────────────────────────────────────


@pytest.fixture()
def clean_stats():
    payload.reset_stats()
    yield payload.stats()
    payload.reset_stats()


def test_record_accumulates_totals_and_top(clean_stats):
    payload.record("tap", 100, False)
    payload.record("get_ui_tree", 5000, False)
    payload.record("search_elements", 20_000, True)

    assert clean_stats.calls == 3
    assert clean_stats.bytes == 25_100
    assert clean_stats.truncated == 1

    summary = clean_stats.summary(top=2)
    assert summary["top"][0]["tool"] == "search_elements"
    assert summary["top"][0]["truncated"] == 1
    assert [r["tool"] for r in summary["top"]] == ["search_elements", "get_ui_tree"]


def test_record_tracks_per_tool_max(clean_stats):
    payload.record("tap", 10, False)
    payload.record("tap", 40, False)
    assert clean_stats.tools["tap"].calls == 2
    assert clean_stats.tools["tap"].bytes == 50
    assert clean_stats.tools["tap"].max_bytes == 40
