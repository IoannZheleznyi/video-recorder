"""Renders a real video with ffmpeg. Skipped when ffmpeg (with zoompan and libvpx-vp9) is missing."""
import json
import shutil
import subprocess

import pytest

import apply_zoom as az


def ffmpeg_supports_zoom():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True).stdout
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True).stdout
    return "zoompan" in filters and "libvpx-vp9" in encoders


needs_ffmpeg = pytest.mark.skipif(not ffmpeg_supports_zoom(),
                                  reason="ffmpeg with zoompan and libvpx-vp9 is not installed")


def make_source(path):
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-t", "3", "-c:v", "libvpx", "-b:v", "1M", "-pix_fmt", "yuv420p", str(path)],
        check=True)


@needs_ffmpeg
def test_zoomed_video_keeps_resolution_and_duration(tmp_path):
    video = tmp_path / "clip.webm"
    make_source(video)
    (tmp_path / "clip.zoom.json").write_text(json.dumps({
        "viewport": {"width": 640, "height": 360}, "fps": 25, "zoom_factor": 2.0, "ramp_sec": 0.4,
        "events": [{"t": 0.5, "x": 500, "y": 100, "type": "in"},
                   {"t": 2.0, "x": 500, "y": 100, "type": "out"}],
    }), encoding="utf-8")
    assert az.process(str(video), supersample=2, log=lambda m: None) == "zoomed"
    output = tmp_path / "clip.zoomed.webm"
    assert output.exists() and output.stat().st_size > 0
    assert az.probe_video_size("ffmpeg", str(output)) == (640, 360)
    info = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(output)], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, universal_newlines=True).stdout
    assert "Duration: 00:00:03" in info
    assert "vp9" in info


@needs_ffmpeg
def test_open_ended_zoom_renders_to_the_end(tmp_path):
    video = tmp_path / "clip.webm"
    make_source(video)
    (tmp_path / "clip.zoom.json").write_text(json.dumps({
        "viewport": {"width": 640, "height": 360},
        "events": [{"t": 1.0, "x": 320, "y": 180, "type": "in"}],
    }), encoding="utf-8")
    assert az.process(str(video), supersample=1, log=lambda m: None) == "zoomed"
    assert az.probe_video_size("ffmpeg", str(tmp_path / "clip.zoomed.webm")) == (640, 360)


@needs_ffmpeg
def test_no_events_copies_the_real_video_unchanged(tmp_path):
    video = tmp_path / "clip.webm"
    make_source(video)
    assert az.process(str(video), log=lambda m: None) == "copied"
    assert (tmp_path / "clip.zoomed.webm").read_bytes() == video.read_bytes()
