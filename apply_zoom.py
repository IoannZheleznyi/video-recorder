"""apply_zoom.py - Camtasia-style zoom post-processing for recorded videos.

Reads the sidecar <video>.zoom.json written by qscript.py and renders a new
.webm in which every zoom-in / zoom-out pair is applied smoothly with ffmpeg's
zoompan filter: ease-in ramp, hold, ease-out ramp, centered on the exact mouse
point and clamped to the frame.

Usage:
    python apply_zoom.py --video video/ACME_GmbH.webm
    python apply_zoom.py --video video/ACME_GmbH.webm --dry-run
    python apply_zoom.py --video video/ACME_GmbH.webm --ffmpeg /opt/ffmpeg/bin/ffmpeg

The zoom logic (event normalization, windows, easing, crop math and the ffmpeg
expressions) is plain Python without ffmpeg, so it can be unit-tested; ffmpeg is
only needed by process() when a video is really rendered.

Sidecar example:
    {"viewport": {"width": 1280, "height": 720}, "fps": 25,
     "zoom_factor": 2.0, "ramp_sec": 0.5,
     "events": [{"t": 3.0, "x": 640, "y": 360, "type": "in"},
                {"t": 8.0, "x": 640, "y": 360, "type": "out"}]}

Rules:
    - events are sorted by time; an event without "type" toggles the state
      (first "in", then "out", ...), as the F5 hotkey does
    - an "in" while already zoomed and an "out" while not zoomed are ignored
    - an "in" without a following "out" holds the zoom to the end of the video
    - the zoom-in starts at the "in" event, the zoom-out starts at the "out"
      event; if the next "in" comes before the previous zoom-out has finished,
      it is delayed until that zoom-out is complete (windows never overlap)
    - no events (or no sidecar): the video is copied unchanged
"""
import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional, Tuple

DEFAULT_FPS = 25
DEFAULT_ZOOM_FACTOR = 2.0
DEFAULT_RAMP_SEC = 0.5
DEFAULT_SUPERSAMPLE = 4
DEFAULT_VIEWPORT = (1280, 720)

SIDECAR_SUFFIX = ".zoom.json"
OUTPUT_SUFFIX = ".zoomed.webm"


class SidecarError(ValueError):
    """The sidecar file is not valid."""


class ZoomError(RuntimeError):
    """ffmpeg is missing or failed."""


@dataclass
class ZoomEvent:
    t: float
    x: float
    y: float
    type: Optional[str] = None


@dataclass
class ZoomWindow:
    t_in: float
    t_out: Optional[float]
    x: float
    y: float


@dataclass
class ZoomPlan:
    width: int
    height: int
    fps: float
    zoom_factor: float
    ramp_sec: float
    events: List[ZoomEvent]


def sidecar_path_for(video_path):
    """<dir>/<name>.zoom.json for <dir>/<name>.webm"""
    return os.path.splitext(os.fspath(video_path))[0] + SIDECAR_SUFFIX


def default_output_path(video_path):
    """<dir>/<name>.zoomed.webm for <dir>/<name>.webm"""
    return os.path.splitext(os.fspath(video_path))[0] + OUTPUT_SUFFIX


def find_sidecar(video_path):
    """Existing sidecar of a video (<name>.zoom.json or <name>.webm.zoom.json), or None."""
    video_path = os.fspath(video_path)
    for candidate in (sidecar_path_for(video_path), video_path + SIDECAR_SUFFIX):
        if os.path.isfile(candidate):
            return candidate
    return None


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SidecarError("%s must be a finite number." % name)
    return float(value)


def parse_sidecar(data):
    """Validate sidecar data (already parsed JSON) and return a ZoomPlan."""
    if not isinstance(data, dict):
        raise SidecarError("The sidecar must be a JSON object.")

    viewport = data.get("viewport") or {}
    if not isinstance(viewport, dict):
        raise SidecarError("viewport must be an object.")
    width = _number(viewport.get("width", DEFAULT_VIEWPORT[0]), "viewport.width")
    height = _number(viewport.get("height", DEFAULT_VIEWPORT[1]), "viewport.height")
    fps = _number(data.get("fps", DEFAULT_FPS), "fps")
    zoom_factor = _number(data.get("zoom_factor", DEFAULT_ZOOM_FACTOR), "zoom_factor")
    ramp_sec = _number(data.get("ramp_sec", DEFAULT_RAMP_SEC), "ramp_sec")
    if width <= 0 or height <= 0:
        raise SidecarError("viewport width and height must be positive.")
    if fps <= 0:
        raise SidecarError("fps must be positive.")
    if zoom_factor < 1:
        raise SidecarError("zoom_factor must be 1 or greater.")
    if ramp_sec < 0:
        raise SidecarError("ramp_sec must not be negative.")

    raw_events = data.get("events", [])
    if not isinstance(raw_events, list):
        raise SidecarError("events must be a list.")
    events = []
    for index, item in enumerate(raw_events):
        if not isinstance(item, dict):
            raise SidecarError("events[%d] must be an object." % index)
        kind = item.get("type")
        if kind is not None and kind not in ("in", "out"):
            raise SidecarError("events[%d].type must be 'in' or 'out'." % index)
        events.append(ZoomEvent(
            t=_number(item.get("t"), "events[%d].t" % index),
            x=_number(item.get("x"), "events[%d].x" % index),
            y=_number(item.get("y"), "events[%d].y" % index),
            type=kind,
        ))

    return ZoomPlan(int(width), int(height), fps, zoom_factor, ramp_sec, events)


def load_sidecar(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise SidecarError("Invalid JSON in %s: %s" % (path, exc)) from exc
    return parse_sidecar(data)


def normalize_events(events):
    """Sort events by time, fill in missing types and drop redundant events."""
    ordered = sorted(
        (ZoomEvent(max(0.0, e.t), e.x, e.y, e.type) for e in events),
        key=lambda e: e.t,
    )
    result = []
    zoomed = False
    for event in ordered:
        kind = event.type or ("out" if zoomed else "in")
        if kind == "in" and not zoomed:
            zoomed = True
        elif kind == "out" and zoomed:
            zoomed = False
        else:
            continue
        result.append(ZoomEvent(event.t, event.x, event.y, kind))
    return result


def _window_end(window, ramp_sec):
    if window.t_out is None:
        return math.inf
    return window.t_out + ramp_sec


def build_windows(events, ramp_sec):
    """Pair every 'in' with the next 'out'. An unpaired last 'in' stays open-ended."""
    windows = []
    start = None
    for event in normalize_events(events):
        if event.type == "in":
            start = event
        elif start is not None:
            windows.append(ZoomWindow(start.t, event.t, start.x, start.y))
            start = None
    if start is not None:
        windows.append(ZoomWindow(start.t, None, start.x, start.y))

    result = []
    previous_end = 0.0
    for window in windows:
        t_in = max(window.t_in, previous_end)
        if window.t_out is not None and window.t_out <= t_in:
            continue
        result.append(ZoomWindow(t_in, window.t_out, window.x, window.y))
        previous_end = _window_end(window, ramp_sec)
    return result


def ease(u):
    """Smoothstep: ease-in-out, 0 -> 0 and 1 -> 1, clamped to [0, 1]."""
    u = min(1.0, max(0.0, u))
    return u * u * (3.0 - 2.0 * u)


def ramp_frames(ramp_sec, fps):
    """Length of one ramp in frames."""
    return ramp_sec * fps


def _level_at_out(window, zoom_factor, ramp_sec):
    """Zoom level reached when the zoom-out starts (less than the factor for short holds)."""
    if ramp_sec <= 0:
        return zoom_factor
    u = (window.t_out - window.t_in) / ramp_sec
    return 1.0 + (zoom_factor - 1.0) * ease(u)


def zoom_at(windows, t, zoom_factor, ramp_sec):
    """Reference model: (zoom, (x, y)) at time t; zoom is 1.0 and the point None outside windows."""
    for window in windows:
        if t < window.t_in:
            return 1.0, None
        point = (window.x, window.y)
        if window.t_out is None or t < window.t_out:
            u = 1.0 if ramp_sec <= 0 else (t - window.t_in) / ramp_sec
            return 1.0 + (zoom_factor - 1.0) * ease(u), point
        if ramp_sec > 0 and t < window.t_out + ramp_sec:
            level = _level_at_out(window, zoom_factor, ramp_sec)
            u = (t - window.t_out) / ramp_sec
            return 1.0 + (level - 1.0) * (1.0 - ease(u)), point
    return 1.0, None


def crop_origin(px, py, zoom, width, height):
    """Top-left corner of the crop centered on (px, py), kept inside the frame.

    The crop is width/zoom x height/zoom:
        x = clamp(px - width/(2*zoom), 0, width - width/zoom)
    """
    crop_w = width / zoom
    crop_h = height / zoom
    x = min(max(px - crop_w / 2.0, 0.0), width - crop_w)
    y = min(max(py - crop_h / 2.0, 0.0), height - crop_h)
    return x, y


def scale_windows(windows, factor_x, factor_y):
    """Map mouse (viewport) coordinates to video pixels."""
    return [ZoomWindow(w.t_in, w.t_out, w.x * factor_x, w.y * factor_y) for w in windows]


def _num(value):
    text = ("%.6f" % value).rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _smooth(u_expr):
    return "(%s)*(%s)*(3-2*(%s))" % (u_expr, u_expr, u_expr)


def _piecewise(variable, segments, tail):
    """if(lt(v,end1),e1,if(lt(v,end2),e2,...tail)) for increasing segment ends."""
    expression = tail
    for end, value in reversed(segments):
        expression = "if(lt(%s,%s),%s,%s)" % (variable, _num(end), value, expression)
    return expression


def zoom_expression(windows, zoom_factor, ramp_sec, fps):
    """zoompan 'z' expression as a function of the output frame number 'on'."""
    ramp = ramp_frames(ramp_sec, fps)
    segments = []
    tail = "1"
    cursor = 0.0
    for window in windows:
        start = window.t_in * fps
        if start > cursor:
            segments.append((start, "1"))
        if ramp > 0:
            rising = "1+(%s-1)*%s" % (_num(zoom_factor),
                                      _smooth("min(1,(on-%s)/%s)" % (_num(start), _num(ramp))))
        else:
            rising = _num(zoom_factor)
        if window.t_out is None:
            tail = rising
            break
        stop = window.t_out * fps
        segments.append((stop, rising))
        cursor = stop
        if ramp > 0:
            level = _level_at_out(window, zoom_factor, ramp_sec)
            falling = "1+(%s-1)*(1-%s)" % (_num(level), _smooth("(on-%s)/%s" % (_num(stop), _num(ramp))))
            segments.append((stop + ramp, falling))
            cursor = stop + ramp
    return _piecewise("on", segments, tail)


def center_expression(windows, ramp_sec, fps, axis):
    """Expression of the zoom center (video pixels) as a function of 'on'."""
    ramp = ramp_frames(ramp_sec, fps)
    values = [_num(w.x if axis == "x" else w.y) for w in windows]
    segments = []
    for window, value in zip(windows[:-1], values[:-1]):
        end = (window.t_out * fps) + ramp
        segments.append((end, value))
    return _piecewise("on", segments, values[-1])


def build_zoompan_filter(windows, zoom_factor, ramp_sec, fps, size, supersample=DEFAULT_SUPERSAMPLE):
    """ffmpeg -vf chain: constant fps, supersampling, zoompan, yuv420p.

    zoompan crops with integer offsets; scaling the input up first (supersample)
    gives sub-pixel precision so the motion does not shake.
    """
    width, height = size
    supersample = max(1, int(supersample))
    z = zoom_expression(windows, zoom_factor, ramp_sec, fps)
    cx = center_expression(windows, ramp_sec, fps, "x")
    cy = center_expression(windows, ramp_sec, fps, "y")
    x = "max(0,min(iw-iw/zoom,(%s)*%d-iw/zoom/2))" % (cx, supersample)
    y = "max(0,min(ih-ih/zoom,(%s)*%d-ih/zoom/2))" % (cy, supersample)

    chain = ["fps=%s" % _num(fps)]
    if supersample > 1:
        chain.append("scale=%d:%d:flags=bicubic" % (width * supersample, height * supersample))
    chain.append("zoompan=z='%s':x='%s':y='%s':d=1:s=%dx%d:fps=%s"
                 % (z, x, y, width, height, _num(fps)))
    chain.append("format=yuv420p")
    return ",".join(chain)


def build_ffmpeg_command(ffmpeg, video, output, video_filter):
    return [
        ffmpeg, "-hide_banner", "-y",
        "-i", video,
        "-vf", video_filter,
        "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "30",
        "-row-mt", "1", "-deadline", "good", "-cpu-used", "4",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-f", "webm",
        output,
    ]


def parse_video_size(ffmpeg_info):
    """Width and height from the text that 'ffmpeg -i file' prints, or None."""
    match = re.search(r"Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b", ffmpeg_info)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def probe_video_size(ffmpeg, video):
    """Real size of the video; None if it cannot be detected."""
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", video],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
    except OSError:
        return None
    return parse_video_size(result.stderr)


def copy_unchanged(video, output):
    if os.path.abspath(video) == os.path.abspath(output):
        return
    temporary = output + ".part"
    shutil.copyfile(video, temporary)
    os.replace(temporary, output)


def process(video, sidecar=None, output=None, ffmpeg="ffmpeg", dry_run=False,
            supersample=DEFAULT_SUPERSAMPLE, log=print):
    """Apply the zoom of the sidecar to the video.

    Returns "zoomed", "copied" (no zoom events: the video is copied unchanged)
    or "dry-run" (the ffmpeg command was only printed).
    """
    video = os.fspath(video)
    output = os.fspath(output) if output else default_output_path(video)
    sidecar = os.fspath(sidecar) if sidecar else find_sidecar(video)

    plan = load_sidecar(sidecar) if sidecar and os.path.isfile(sidecar) else None
    windows = build_windows(plan.events, plan.ramp_sec) if plan else []

    if not windows:
        if dry_run:
            log("No zoom events: the video would be copied unchanged to %s" % output)
            return "dry-run"
        copy_unchanged(video, output)
        log("No zoom events: copied unchanged to %s" % output)
        return "copied"

    size = None if dry_run else probe_video_size(ffmpeg, video)
    video_w, video_h = size or (plan.width, plan.height)
    windows = scale_windows(windows, video_w / float(plan.width), video_h / float(plan.height))
    video_filter = build_zoompan_filter(
        windows, plan.zoom_factor, plan.ramp_sec, plan.fps, (video_w, video_h), supersample)

    temporary = output + ".part"
    if dry_run:
        log(shlex.join(build_ffmpeg_command(ffmpeg, video, output, video_filter)))
        return "dry-run"

    command = build_ffmpeg_command(ffmpeg, video, temporary, video_filter)
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True)
    except FileNotFoundError as exc:
        raise ZoomError("ffmpeg was not found ('%s'). Install it or pass --ffmpeg <path>." % ffmpeg) from exc
    if result.returncode != 0:
        if os.path.exists(temporary):
            os.remove(temporary)
        tail = "\n".join(result.stderr.strip().splitlines()[-8:])
        raise ZoomError("ffmpeg failed (exit code %d):\n%s" % (result.returncode, tail))
    os.replace(temporary, output)
    log("Zoomed video written to %s" % output)
    return "zoomed"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Apply the Camtasia-style zoom of a sidecar to a video.")
    parser.add_argument("--video", required=True, help="input .webm video")
    parser.add_argument("--sidecar", default=None,
                        help="zoom sidecar (default: <video>.zoom.json next to the video)")
    parser.add_argument("--output", default=None, help="output file (default: <video>.zoomed.webm)")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="path to the ffmpeg binary (default: ffmpeg)")
    parser.add_argument("--dry-run", action="store_true", help="print the ffmpeg command without encoding")
    parser.add_argument("--supersample", type=int, default=DEFAULT_SUPERSAMPLE,
                        help="upscale factor before zoompan for smooth motion (default: %d)"
                             % DEFAULT_SUPERSAMPLE)
    args = parser.parse_args(argv)

    if not os.path.isfile(args.video):
        print("Video not found: %s" % args.video, file=sys.stderr)
        return 1
    try:
        process(args.video, args.sidecar, args.output, args.ffmpeg, args.dry_run, args.supersample)
    except (SidecarError, ZoomError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
