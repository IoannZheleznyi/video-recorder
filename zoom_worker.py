"""zoom_worker.py - background worker that applies the zoom effect to uploaded videos.

It runs in its own container built from the same image as the web service
(see docker-compose.yml) and shares the `uploads` volume with it. The worker
polls PostgreSQL for videos whose process_status is 'pending', renders them
with apply_zoom.py (ffmpeg) and stores the result:

    pending -> processing -> done    processed_file_path, processed_video_url, processed_at
                          -> failed  process_error

A video is queued by POST /upload (when a zoom sidecar is uploaded with it) or
by POST /jobs/<id>/process. A video without zoom events is copied unchanged.

Environment variables:
    DB_*                    database settings (see web_service.py)
    FFMPEG_PATH             ffmpeg binary (default: ffmpeg)
    ZOOM_SUPERSAMPLE        upscale factor before zoompan (default: 4)
    WORKER_POLL_SECONDS     pause between polls when the queue is empty (default: 2)
    PUBLIC_BASE_URL         used only if a job has no base URL (default: http://localhost:8000/)
"""
import os
import sys
import time
from urllib.parse import quote

import psycopg2
import psycopg2.extras

import apply_zoom
from web_service import connect_with_retry

FFMPEG = os.environ.get("FFMPEG_PATH", "ffmpeg")
SUPERSAMPLE = int(os.environ.get("ZOOM_SUPERSAMPLE", str(apply_zoom.DEFAULT_SUPERSAMPLE)))
POLL_SECONDS = float(os.environ.get("WORKER_POLL_SECONDS", "2"))
DEFAULT_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000/")

CLAIM_SQL = """
UPDATE videos SET process_status = 'processing', process_error = NULL
WHERE id = (
    SELECT id FROM videos WHERE process_status = 'pending'
    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
)
RETURNING id, company_name, file_path, zoom_file_path, process_base_url, updated_at
"""

FINISH_SQL = """
UPDATE videos SET process_status = 'done', process_error = NULL,
    processed_file_path = %s, processed_video_url = %s, processed_at = NOW()
WHERE id = %s AND updated_at = %s AND process_status = 'processing'
"""

FAIL_SQL = """
UPDATE videos SET process_status = 'failed', process_error = %s
WHERE id = %s AND updated_at = %s AND process_status = 'processing'
"""


def log(message):
    print("[zoom_worker] %s" % message, flush=True)


def reset_stuck_jobs(conn):
    """Jobs left in 'processing' by a stopped worker go back to the queue."""
    with conn.cursor() as cur:
        cur.execute("UPDATE videos SET process_status = 'pending' "
                    "WHERE process_status = 'processing'")
        count = cur.rowcount
    conn.commit()
    if count:
        log("%d interrupted job(s) put back into the queue" % count)


def claim_job(conn):
    """Take the oldest pending job (several workers never get the same one)."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(CLAIM_SQL)
        job = cur.fetchone()
    conn.commit()
    return job


def processed_url(job, output_path):
    base = job["process_base_url"] or DEFAULT_BASE_URL
    if not base.endswith("/"):
        base += "/"
    return base + "media/" + quote(os.path.basename(output_path))


def run_job(conn, job):
    video = job["file_path"]
    output = apply_zoom.default_output_path(video)
    log("job %d (%s): processing %s" % (job["id"], job["company_name"], os.path.basename(video)))
    try:
        if not os.path.isfile(video):
            raise apply_zoom.ZoomError("The video file does not exist: %s" % video)
        action = apply_zoom.process(
            video, job["zoom_file_path"], output, ffmpeg=FFMPEG,
            supersample=SUPERSAMPLE, log=lambda message: None)
    except Exception as exc:
        message = str(exc)[:2000]
        log("job %d failed: %s" % (job["id"], message.splitlines()[0] if message else exc))
        with conn.cursor() as cur:
            cur.execute(FAIL_SQL, (message, job["id"], job["updated_at"]))
        conn.commit()
        return

    with conn.cursor() as cur:
        cur.execute(FINISH_SQL, (output, processed_url(job, output), job["id"], job["updated_at"]))
        stored = cur.rowcount
    conn.commit()
    if stored:
        log("job %d done (%s): %s" % (job["id"], action, os.path.basename(output)))
    else:
        log("job %d: the video was replaced while it was processed, result discarded" % job["id"])
        try:
            os.remove(output)
        except OSError:
            pass


def main():
    conn = connect_with_retry()
    reset_stuck_jobs(conn)
    log("worker started, ffmpeg: %s" % FFMPEG)
    while True:
        try:
            job = claim_job(conn)
            if job is None:
                time.sleep(POLL_SECONDS)
                continue
            run_job(conn, job)
        except psycopg2.OperationalError as exc:
            log("database connection lost: %s" % str(exc).strip())
            try:
                conn.close()
            except psycopg2.Error:
                pass
            time.sleep(POLL_SECONDS)
            conn = connect_with_retry()
            reset_stuck_jobs(conn)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
