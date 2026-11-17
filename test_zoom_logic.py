"""Unit tests of the zoom logic in apply_zoom.py (no ffmpeg needed)."""
import json
import re

import pytest

import apply_zoom as az

FPS = 25
ZOOM = 2.0
RAMP = 0.5
W, H = 1280, 720

SPEC_SIDECAR = {
    "viewport": {"width": 1280, "height": 720},
    "fps": 25,
    "zoom_factor": 2.0,
    "ramp_sec": 0.5,
    "events": [
        {"t": 3.0, "x": 640, "y": 360, "type": "in"},
        {"t": 8.0, "x": 640, "y": 360, "type": "out"},
    ],
}


def ev(t, x=640, y=360, kind="in"):
    return az.ZoomEvent(t, x, y, kind)


def eval_expr(expression, **variables):
    """Evaluate an ffmpeg expression (if/lt/min/max) with Python."""
    python = re.sub(r"\bif\(", "if_(", expression)
    env = {
        "if_": lambda c, a, b: a if c else b,
        "lt": lambda a, b: 1.0 if a < b else 0.0,
        "min": min,
        "max": max,
    }
    env.update(variables)
    return eval(python, {"__builtins__": {}}, env)


def windows_of(*events):
    return az.build_windows(list(events), RAMP)


def test_ease_endpoints_midpoint_and_clamping():
    assert az.ease(0) == 0
    assert az.ease(1) == 1
    assert az.ease(0.5) == pytest.approx(0.5)
    assert az.ease(-1) == 0
    assert az.ease(2) == 1


def test_ease_is_smooth_not_linear():
    assert az.ease(0.1) < 0.1
    assert az.ease(0.9) > 0.9
    values = [az.ease(i / 20.0) for i in range(21)]
    assert values == sorted(values)


def test_ramp_frame_calculation():
    assert az.ramp_frames(0.5, 25) == pytest.approx(12.5)
    assert az.ramp_frames(1.0, 30) == pytest.approx(30)
    assert az.ramp_frames(0, 25) == 0


@pytest.mark.parametrize("px,py,zoom,expected", [
    (640, 360, 2.0, (320, 180)),
    (0, 0, 2.0, (0, 0)),
    (1280, 720, 2.0, (640, 360)),
    (1100, 150, 2.0, (640, 0)),
    (100, 700, 2.0, (0, 360)),
    (640, 360, 1.0, (0, 0)),
    (640, 360, 4.0, (480, 270)),
])
def test_crop_origin_centers_on_the_point_and_stays_in_frame(px, py, zoom, expected):
    x, y = az.crop_origin(px, py, zoom, W, H)
    assert (x, y) == pytest.approx(expected)
    crop_w, crop_h = W / zoom, H / zoom
    assert 0 <= x <= W - crop_w
    assert 0 <= y <= H - crop_h


def test_crop_is_centered_on_the_exact_point_when_not_clamped():
    px, py, zoom = 700.0, 300.0, 2.0
    x, y = az.crop_origin(px, py, zoom, W, H)
    assert x + (W / zoom) / 2 == pytest.approx(px)
    assert y + (H / zoom) / 2 == pytest.approx(py)


def test_scale_windows_maps_mouse_to_video_pixels():
    windows = [az.ZoomWindow(1, 2, 640, 360)]
    scaled = az.scale_windows(windows, 0.5, 2.0)
    assert (scaled[0].x, scaled[0].y) == (320, 720)
    assert (scaled[0].t_in, scaled[0].t_out) == (1, 2)


def test_normalize_sorts_events_by_time():
    events = [ev(8, kind="out"), ev(3, kind="in")]
    assert [e.type for e in az.normalize_events(events)] == ["in", "out"]
    assert [e.t for e in az.normalize_events(events)] == [3, 8]


def test_events_without_type_toggle_like_f5():
    events = [az.ZoomEvent(1, 10, 10), az.ZoomEvent(2, 10, 10),
              az.ZoomEvent(3, 20, 20), az.ZoomEvent(4, 20, 20)]
    assert [e.type for e in az.normalize_events(events)] == ["in", "out", "in", "out"]


def test_redundant_events_are_dropped():
    events = [ev(1, kind="out"), ev(2, kind="in"), ev(3, kind="in"), ev(4, kind="out"), ev(5, kind="out")]
    result = az.normalize_events(events)
    assert [(e.t, e.type) for e in result] == [(2, "in"), (4, "out")]


def test_negative_times_are_clamped_to_zero():
    assert az.normalize_events([ev(-1.5, kind="in")])[0].t == 0


def test_pairs_each_in_with_the_next_out():
    windows = windows_of(ev(3, 100, 200, "in"), ev(8, 300, 400, "out"))
    assert windows == [az.ZoomWindow(3, 8, 100, 200)]


def test_multiple_in_out_pairs():
    windows = windows_of(
        ev(1, 100, 100, "in"), ev(4, 100, 100, "out"),
        ev(6, 900, 500, "in"), ev(9, 900, 500, "out"),
    )
    assert [(w.t_in, w.t_out, w.x, w.y) for w in windows] == [(1, 4, 100, 100), (6, 9, 900, 500)]


def test_open_ended_zoom_has_no_end():
    windows = windows_of(ev(2, kind="in"), ev(5, kind="out"), ev(7, 50, 60, "in"))
    assert windows[-1] == az.ZoomWindow(7, None, 50, 60)


def test_next_zoom_in_waits_for_the_previous_zoom_out_to_finish():
    windows = windows_of(ev(1, kind="in"), ev(4, kind="out"), ev(4.2, 5, 5, "in"), ev(9, 5, 5, "out"))
    assert windows[1].t_in == pytest.approx(4.5)


def test_pair_that_collapses_after_the_delay_is_dropped():
    windows = windows_of(ev(1, kind="in"), ev(4, kind="out"), ev(4.1, kind="in"), ev(4.3, kind="out"))
    assert len(windows) == 1


def test_zero_length_pair_is_dropped():
    assert windows_of(ev(3, kind="in"), ev(3, kind="out")) == []


def test_zoom_curve_phases():
    windows = windows_of(ev(3, kind="in"), ev(8, kind="out"))
    z = lambda t: az.zoom_at(windows, t, ZOOM, RAMP)[0]
    assert z(0) == 1.0
    assert z(2.99) == 1.0
    assert z(3.0) == pytest.approx(1.0)
    assert z(3.25) == pytest.approx(1.5)
    assert z(3.5) == pytest.approx(2.0)
    assert z(5.0) == pytest.approx(2.0)
    assert z(7.99) == pytest.approx(2.0)
    assert z(8.25) == pytest.approx(1.5)
    assert z(8.5) == pytest.approx(1.0)
    assert z(20) == 1.0


def test_ramps_are_eased_not_linear():
    windows = windows_of(ev(0, kind="in"), ev(5, kind="out"))
    z = lambda t: az.zoom_at(windows, t, ZOOM, RAMP)[0]
    assert z(0.05) < 1.0 + 0.1 * 0.5
    assert z(0.45) > 1.0 + 0.9 * 0.5
    samples = [z(i * 0.02) for i in range(26)]
    assert samples == sorted(samples)


def test_open_ended_zoom_holds_to_the_end_of_the_video():
    windows = windows_of(ev(2, 300, 200, "in"))
    for t in (2.5, 10, 100, 10000):
        zoom, point = az.zoom_at(windows, t, ZOOM, RAMP)
        assert zoom == pytest.approx(2.0)
        assert point == (300, 200)


def test_short_hold_zooms_out_from_the_reached_level():
    windows = windows_of(ev(1, kind="in"), ev(1.25, kind="out"))
    peak = az.zoom_at(windows, 1.25, ZOOM, RAMP)[0]
    assert 1.0 < peak < 2.0
    assert az.zoom_at(windows, 1.25 + RAMP / 2, ZOOM, RAMP)[0] < peak
    assert az.zoom_at(windows, 1.25 + RAMP, ZOOM, RAMP)[0] == pytest.approx(1.0)


def test_zero_ramp_switches_instantly():
    windows = az.build_windows([ev(1, kind="in"), ev(3, kind="out")], 0)
    assert az.zoom_at(windows, 0.99, ZOOM, 0)[0] == 1.0
    assert az.zoom_at(windows, 1.0, ZOOM, 0)[0] == pytest.approx(2.0)
    assert az.zoom_at(windows, 3.0, ZOOM, 0)[0] == 1.0


@pytest.mark.parametrize("events", [
    [ev(3, kind="in"), ev(8, kind="out")],
    [ev(1, 100, 100, "in"), ev(4, 100, 100, "out"), ev(6, 1200, 650, "in"), ev(9, 1200, 650, "out")],
    [ev(2, 300, 200, "in"), ev(5, 300, 200, "out"), ev(7, 50, 60, "in")],
    [ev(1, kind="in"), ev(1.25, kind="out"), ev(3, 10, 10, "in")],
])
def test_ffmpeg_expressions_match_the_reference_model(events):
    windows = az.build_windows(events, RAMP)
    z_expr = az.zoom_expression(windows, ZOOM, RAMP, FPS)
    cx_expr = az.center_expression(windows, RAMP, FPS, "x")
    cy_expr = az.center_expression(windows, RAMP, FPS, "y")
    supersample = 4
    iw, ih = W * supersample, H * supersample
    x_expr = "max(0,min(iw-iw/zoom,(%s)*%d-iw/zoom/2))" % (cx_expr, supersample)
    y_expr = "max(0,min(ih-ih/zoom,(%s)*%d-ih/zoom/2))" % (cy_expr, supersample)

    for frame in range(0, 12 * FPS):
        t = frame / float(FPS)
        zoom = eval_expr(z_expr, on=frame)
        expected_zoom, point = az.zoom_at(windows, t, ZOOM, RAMP)
        assert zoom == pytest.approx(expected_zoom, abs=1e-6)
        if point is not None:
            x = eval_expr(x_expr, on=frame, iw=iw, ih=ih, zoom=zoom)
            y = eval_expr(y_expr, on=frame, iw=iw, ih=ih, zoom=zoom)
            ex, ey = az.crop_origin(point[0], point[1], expected_zoom, W, H)
            assert x == pytest.approx(ex * supersample, abs=1e-4)
            assert y == pytest.approx(ey * supersample, abs=1e-4)


def test_filter_chain_contents():
    windows = windows_of(ev(3, kind="in"), ev(8, kind="out"))
    chain = az.build_zoompan_filter(windows, ZOOM, RAMP, FPS, (W, H), supersample=4)
    assert chain.startswith("fps=25,scale=5120:2880")
    assert "zoompan=z='" in chain
    assert ":d=1:s=1280x720:fps=25" in chain
    assert chain.endswith("format=yuv420p")


def test_filter_without_supersampling_has_no_scale_step():
    windows = windows_of(ev(3, kind="in"), ev(8, kind="out"))
    chain = az.build_zoompan_filter(windows, ZOOM, RAMP, FPS, (W, H), supersample=1)
    assert "scale=" not in chain
    assert "*1-iw/zoom/2" in chain


def test_ffmpeg_command_encodes_vp9_webm_at_the_end():
    command = az.build_ffmpeg_command("ffmpeg", "in.webm", "out.webm", "VF")
    assert command[0] == "ffmpeg"
    assert command[command.index("-i") + 1] == "in.webm"
    assert command[command.index("-vf") + 1] == "VF"
    assert command[command.index("-c:v") + 1] == "libvpx-vp9"
    assert command[-1] == "out.webm"


def test_parse_video_size_from_ffmpeg_output():
    text = ("  Stream #0:0: Video: vp8, yuv420p(tv, progressive), 1280x720, "
            "SAR 1:1 DAR 16:9, 25 fps, 25 tbr, 1k tbn (default)")
    assert az.parse_video_size(text) == (1280, 720)
    assert az.parse_video_size("Stream #0:0: Video: h264 (avc1 / 0x31637661), yuv420p, 1920x1080 [SAR 1:1]") == (1920, 1080)
    assert az.parse_video_size("no video here") is None


def test_parse_sidecar_from_the_spec():
    plan = az.parse_sidecar(SPEC_SIDECAR)
    assert (plan.width, plan.height, plan.fps) == (1280, 720, 25)
    assert (plan.zoom_factor, plan.ramp_sec) == (2.0, 0.5)
    assert [(e.t, e.x, e.y, e.type) for e in plan.events] == [(3.0, 640, 360, "in"), (8.0, 640, 360, "out")]


def test_old_sidecar_without_type_and_without_settings():
    plan = az.parse_sidecar({"events": [{"t": 1, "x": 5, "y": 6}, {"t": 4, "x": 5, "y": 6}]})
    assert (plan.width, plan.height) == (1280, 720)
    assert (plan.fps, plan.zoom_factor, plan.ramp_sec) == (25, 2.0, 0.5)
    windows = az.build_windows(plan.events, plan.ramp_sec)
    assert windows == [az.ZoomWindow(1, 4, 5, 6)]


@pytest.mark.parametrize("data", [
    [],
    {"events": "nope"},
    {"events": [5]},
    {"events": [{"t": "1", "x": 1, "y": 1}]},
    {"events": [{"t": 1, "x": 1, "y": 1, "type": "zoom"}]},
    {"zoom_factor": 0.5, "events": []},
    {"ramp_sec": -1, "events": []},
    {"fps": 0, "events": []},
    {"viewport": {"width": 0, "height": 720}, "events": []},
])
def test_invalid_sidecars_are_rejected(data):
    with pytest.raises(az.SidecarError):
        az.parse_sidecar(data)


def test_load_sidecar_reports_broken_json(tmp_path):
    path = tmp_path / "bad.zoom.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(az.SidecarError):
        az.load_sidecar(str(path))


def test_sidecar_naming(tmp_path):
    video = str(tmp_path / "ACME_GmbH.webm")
    assert az.sidecar_path_for(video) == str(tmp_path / "ACME_GmbH.zoom.json")
    assert az.default_output_path(video) == str(tmp_path / "ACME_GmbH.zoomed.webm")
    assert az.find_sidecar(video) is None
    (tmp_path / "ACME_GmbH.webm.zoom.json").write_text("{}", encoding="utf-8")
    assert az.find_sidecar(video) == video + ".zoom.json"
    (tmp_path / "ACME_GmbH.zoom.json").write_text("{}", encoding="utf-8")
    assert az.find_sidecar(video) == str(tmp_path / "ACME_GmbH.zoom.json")


def make_video(tmp_path, with_sidecar=None):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"not a real video, only bytes to copy")
    if with_sidecar is not None:
        (tmp_path / "clip.zoom.json").write_text(json.dumps(with_sidecar), encoding="utf-8")
    return video


def test_no_sidecar_copies_the_video_unchanged(tmp_path):
    video = make_video(tmp_path)
    messages = []
    result = az.process(str(video), log=messages.append)
    output = tmp_path / "clip.zoomed.webm"
    assert result == "copied"
    assert output.read_bytes() == video.read_bytes()
    assert "unchanged" in messages[0]


def test_sidecar_without_events_copies_the_video_unchanged(tmp_path):
    video = make_video(tmp_path, {"viewport": {"width": 1280, "height": 720}, "events": []})
    assert az.process(str(video), log=lambda m: None) == "copied"
    assert (tmp_path / "clip.zoomed.webm").read_bytes() == video.read_bytes()


def test_events_that_form_no_pair_also_copy_unchanged(tmp_path):
    video = make_video(tmp_path, {"events": [{"t": 2, "x": 1, "y": 1, "type": "out"}]})
    assert az.process(str(video), log=lambda m: None) == "copied"


def test_dry_run_prints_the_command_and_encodes_nothing(tmp_path):
    video = make_video(tmp_path, SPEC_SIDECAR)
    lines = []
    result = az.process(str(video), dry_run=True, ffmpeg="ffmpeg-not-installed", log=lines.append)
    assert result == "dry-run"
    assert len(lines) == 1
    assert lines[0].startswith("ffmpeg-not-installed ")
    assert "zoompan" in lines[0] and "libvpx-vp9" in lines[0]
    assert not (tmp_path / "clip.zoomed.webm").exists()


def test_dry_run_without_events_says_the_video_would_be_copied(tmp_path):
    video = make_video(tmp_path)
    lines = []
    assert az.process(str(video), dry_run=True, log=lines.append) == "dry-run"
    assert "copied unchanged" in lines[0]
    assert not (tmp_path / "clip.zoomed.webm").exists()


def test_missing_ffmpeg_gives_a_clear_error(tmp_path):
    video = make_video(tmp_path, SPEC_SIDECAR)
    with pytest.raises(az.ZoomError) as error:
        az.process(str(video), ffmpeg=str(tmp_path / "no-such-ffmpeg"), log=lambda m: None)
    assert "--ffmpeg" in str(error.value)


def test_cli_dry_run_prints_the_ffmpeg_command(tmp_path, capsys):
    video = make_video(tmp_path, SPEC_SIDECAR)
    assert az.main(["--video", str(video), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "zoompan" in out
    assert not (tmp_path / "clip.zoomed.webm").exists()


def test_cli_reports_a_missing_video(tmp_path, capsys):
    assert az.main(["--video", str(tmp_path / "missing.webm")]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_reports_a_broken_sidecar(tmp_path, capsys):
    video = make_video(tmp_path)
    (tmp_path / "clip.zoom.json").write_text("{broken", encoding="utf-8")
    assert az.main(["--video", str(video)]) == 1
    assert "ERROR" in capsys.readouterr().err
