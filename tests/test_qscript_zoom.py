"""Zoom capture helpers of qscript.py (no browser needed)."""
import json
import os

import apply_zoom
import qscript


def reset(t0=1000.0):
    qscript._zoom.update(events=[], zoomed=False, t0=t0)


def test_hotkey_toggle_alternates_in_and_out():
    reset()
    kinds = [qscript._record_zoom(100, 200, (1000 + i) * 1000) for i in range(4)]
    assert kinds == ["in", "out", "in", "out"]
    assert [e["type"] for e in qscript._zoom["events"]] == kinds


def test_event_time_is_seconds_since_video_start_and_point_is_kept():
    reset(t0=1000.0)
    qscript._record_zoom(640.4, 359.6, 1003500)
    assert qscript._zoom["events"] == [{"t": 3.5, "x": 640, "y": 360, "type": "in"}]


def test_event_time_never_negative():
    reset(t0=1000.0)
    qscript._record_zoom(1, 2, 999000)
    assert qscript._zoom["events"][0]["t"] == 0


def test_no_events_means_no_sidecar(tmp_path):
    reset()
    video = str(tmp_path / "ACME_GmbH.webm")
    assert qscript.write_zoom_sidecar(video) is None
    assert os.listdir(str(tmp_path)) == []


def test_stale_sidecar_is_removed_when_there_are_no_events(tmp_path):
    reset()
    video = str(tmp_path / "ACME_GmbH.webm")
    stale = tmp_path / "ACME_GmbH.zoom.json"
    stale.write_text("{}", encoding="utf-8")
    assert qscript.write_zoom_sidecar(video) is None
    assert not stale.exists()


def test_sidecar_is_written_in_the_documented_format(tmp_path):
    reset(t0=500.0)
    qscript._record_zoom(640, 360, 503000)
    qscript._record_zoom(640, 360, 508000)
    video = str(tmp_path / "ACME_GmbH.webm")
    path = qscript.write_zoom_sidecar(video)
    assert path == str(tmp_path / "ACME_GmbH.zoom.json")
    data = json.loads(open(path, encoding="utf-8").read())
    assert data == {
        "viewport": {"width": 1280, "height": 720},
        "fps": 25,
        "zoom_factor": 2.0,
        "ramp_sec": 0.5,
        "events": [
            {"t": 3.0, "x": 640, "y": 360, "type": "in"},
            {"t": 8.0, "x": 640, "y": 360, "type": "out"},
        ],
    }
    plan = apply_zoom.parse_sidecar(data)
    assert len(plan.events) == 2
    assert apply_zoom.find_sidecar(video) == path


def test_zoom_at_without_a_page_does_nothing():
    qscript._state["page"] = None
    assert qscript.ZoomAt(10, 10) is None


def test_zoom_at_is_disabled_by_the_switch():
    class Page:
        def evaluate(self, *args):
            raise AssertionError("must not be called")

    qscript.ENABLE_ZOOM = False
    try:
        assert qscript.ZoomAt(10, 10, page=Page()) is None
    finally:
        qscript.ENABLE_ZOOM = True
