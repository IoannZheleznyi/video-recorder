"""End-to-end check of the running Docker stack.

Skipped unless RUN_DOCKER_TESTS=1 (start the stack first: docker compose up --build -d).
SERVICE_URL overrides the address of the web service (default http://127.0.0.1:8000).
"""
import json
import os
import shutil
import subprocess
import time

import pytest

SERVICE_URL = os.environ.get("SERVICE_URL", "http://127.0.0.1:8000")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
    reason="set RUN_DOCKER_TESTS=1 and start the Docker stack to run these tests",
)


def compose(*args, **kwargs):
    return subprocess.run(["docker", "compose"] + list(args), cwd=ROOT, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **kwargs)


@pytest.mark.parametrize("service", ["web", "worker"])
def test_ffmpeg_with_zoompan_is_installed_in_the_image(service):
    filters = compose("exec", "-T", service, "ffmpeg", "-hide_banner", "-filters").stdout.decode()
    encoders = compose("exec", "-T", service, "ffmpeg", "-hide_banner", "-encoders").stdout.decode()
    assert "zoompan" in filters
    assert "libvpx-vp9" in encoders


def test_uploaded_video_is_zoomed_and_the_result_is_stored():
    import requests

    video = compose(
        "exec", "-T", "worker", "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=1280x720:rate=25", "-t", "3", "-c:v", "libvpx", "-b:v", "1M",
        "-f", "webm", "-").stdout
    assert len(video) > 1000
    sidecar = json.dumps({
        "viewport": {"width": 1280, "height": 720}, "fps": 25, "zoom_factor": 2.0, "ramp_sec": 0.4,
        "events": [{"t": 0.5, "x": 900, "y": 200, "type": "in"},
                   {"t": 2.0, "x": 900, "y": 200, "type": "out"}],
    })
    company = "Docker Test %d" % int(time.time())
    response = requests.post(
        SERVICE_URL + "/upload",
        files={"file": ("test.webm", video, "video/webm"),
               "zoom_file": ("test.zoom.json", sidecar.encode(), "application/json")},
        data={"company_name": company}, timeout=60)
    assert response.status_code == 200
    assert response.json()["process_status"] == "pending"

    deadline = time.time() + 180
    info = {}
    while time.time() < deadline:
        info = requests.get(SERVICE_URL + "/get_processed_url", params={"company_name": company},
                            timeout=10).json()
        if info["status"] in ("done", "failed"):
            break
        time.sleep(2)
    assert info["status"] == "done", info
    processed = requests.get(info["processed_video_url"], timeout=30)
    assert processed.status_code == 200
    assert processed.headers["Content-Type"].startswith("video/webm")
    assert len(processed.content) > 1000
