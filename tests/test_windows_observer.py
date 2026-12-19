"""Layered Windows observer: mock UIA, mock OCR, pure standard-library fallback."""
from __future__ import annotations

from pathlib import Path

from agent_evolution_protocol.coordination import (
    liveness_sentinel, physical_delivery, windows_observer,
)


def _snap(**overrides):
    base = dict(window_present=True, target_hwnd=7, foreground_hwnd=7,
                window_title="WorkBuddy", composer_text=None,
                conversation_text=None, clipboard_text=None)
    base.update(overrides)
    return base


class TestDetectQuota:
    def test_detects_rate_and_usage_limit_phrases(self):
        assert windows_observer.detect_quota("Rate limit reached, try later") == "rate limit"
        assert windows_observer.detect_quota("Usage Limit exceeded") == "usage limit"
        assert windows_observer.detect_quota("当前额度已用完") == "额度"
        assert windows_observer.detect_quota("normal conversation text") == ""

    def test_available_layers_is_a_boolean_map(self):
        layers = windows_observer.available_layers()
        assert set(layers) == {"uia", "ocr"}
        assert all(isinstance(value, bool) for value in layers.values())


class TestLayers:
    def test_stdlib_fallback_without_any_optional_reader(self):
        observation = windows_observer.observe(
            uia=lambda hwnd: None, include_ocr=False,
            base_probe=lambda: _snap(clipboard_text="clip"))
        assert observation["schema"] == windows_observer.SCHEMA
        assert observation["layers"] == ["stdlib"]
        assert observation["window_title"] == "WorkBuddy"
        assert observation["clipboard_text"] == "clip"
        assert observation["composer_text"] is None
        assert observation["conversation_text"] is None
        assert observation["uia_used"] is False
        assert observation["ocr_used"] is False
        assert observation["quota_detected"] is False

    def test_default_observe_never_raises_off_windows(self):
        observation = windows_observer.observe()
        assert observation["schema"] == windows_observer.SCHEMA
        assert windows_observer.LAYER_STDLIB in observation["layers"]

    def test_layer1_uia_supplies_composer_and_conversation_and_skips_ocr(self):
        def uia(hwnd):
            return {"composer_text": "draft text", "conversation_text": "older message\nTASK-42",
                    "window_title": "Chat Window"}

        def ocr(_image):
            raise AssertionError("OCR must not run when UIA supplied both texts")

        observation = windows_observer.observe(
            hwnd=7, uia=uia, ocr=ocr, capture=lambda hwnd: {"composer": object()},
            base_probe=lambda: _snap(window_title="Old Title"))
        assert observation["uia_used"] is True
        assert observation["ocr_used"] is False
        assert observation["layers"] == ["stdlib", "uia"]
        assert observation["window_title"] == "Chat Window"
        assert observation["composer_text"] == "draft text"
        assert "TASK-42" in observation["conversation_text"]

    def test_layer2_ocr_runs_when_uia_tree_is_empty(self):
        images = {"composer": b"composer-bytes", "conversation": b"conversation-bytes"}
        seen: list = []

        def ocr(image):
            seen.append(image)
            if image == b"composer-bytes":
                return {"text": "", "lines": []}
            return {"text": "hello there\nWATCH-99 arrived", "lines": ["hello there", "WATCH-99 arrived"]}

        observation = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None, ocr=ocr,
            capture=lambda hwnd: images,
            base_probe=lambda: _snap())
        assert observation["uia_used"] is False
        assert observation["ocr_used"] is True
        assert observation["layers"] == ["stdlib", "ocr"]
        assert observation["composer_text"] == ""
        assert "WATCH-99 arrived" in observation["conversation_text"]
        assert seen == [b"composer-bytes", b"conversation-bytes"]
        assert "WATCH-99 arrived" in observation["ocr_text"]
        assert observation["quota_detected"] is False

    def test_layer2_ocr_detects_quota_banner(self):
        def ocr(image):
            return "Usage limit reached. Try again in 2 hours."

        observation = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None, ocr=ocr,
            capture=lambda hwnd: {"composer": b"c", "conversation": b"v"},
            base_probe=lambda: _snap())
        assert observation["ocr_used"] is True
        assert observation["quota_detected"] is True
        assert observation["quota_phrase"] == "usage limit"

    def test_ocr_observation_reaches_delivery_verified(self):
        marker = "MARKER-20261220"
        before = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None,
            ocr=lambda image: "old conversation",
            capture=lambda hwnd: {"conversation": b"v"},
            base_probe=lambda: _snap())
        after = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None,
            ocr=lambda image: f"old conversation\n{marker}",
            capture=lambda hwnd: {"conversation": b"v"},
            base_probe=lambda: _snap())
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, before=before, after=after, marker=marker)
        assert receipt["state"] == physical_delivery.DELIVERY_VERIFIED
        assert receipt["checks"]["marker_in_conversation"] is True


class TestQuotaFeedback:
    def test_ocr_quota_signal_feeds_liveness_sentinel(self, tmp_path):
        root = tmp_path / "coord"
        (root / "messages").mkdir(parents=True)
        observation = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None,
            ocr=lambda image: "Rate limit exceeded",
            capture=lambda hwnd: {"conversation": b"v"},
            base_probe=lambda: _snap())
        record = windows_observer.apply_quota_signal(root, "qoder", observation)
        assert record is not None
        assert record["schema"] == liveness_sentinel.QUOTA_SCHEMA
        assert record["source"] == "ocr"
        assert record["reason"] == "usage_limit"
        report = liveness_sentinel.probe(root, agents=["qoder"], process_alive=lambda pid: True,
                                         window_title=lambda pid: None)
        row = report["agents"][0]
        assert row["state"] == liveness_sentinel.QUOTA_EXHAUSTED
        assert row["quota"]["source"] == "ocr"

    def test_no_quota_banner_writes_nothing(self, tmp_path):
        root = tmp_path / "coord"
        (root / "messages").mkdir(parents=True)
        observation = windows_observer.observe(
            hwnd=7, uia=lambda hwnd: None, ocr=lambda image: "all good",
            capture=lambda hwnd: {"conversation": b"v"}, base_probe=lambda: _snap())
        assert windows_observer.apply_quota_signal(root, "qoder", observation) is None
        assert not (root / "liveness" / "quota").exists()

    def test_make_probe_is_zero_argument(self):
        probe = windows_observer.make_probe(
            uia=lambda hwnd: {"composer_text": "", "conversation_text": "ok"},
            include_ocr=False, base_probe=lambda: _snap())
        value = probe()
        assert value["conversation_text"] == "ok"
        assert value["layers"] == ["stdlib", "uia"]
