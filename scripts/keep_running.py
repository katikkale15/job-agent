"""Keep a long prepare run going while you're away: `uv run python scripts/keep_running.py`.

Every minute it checks that the dashboard (and so the worker) is up, starting it again if it
has stopped, and gives prepares that failed for a passing reason (a site's 429, a timeout, the
worker restarting, a network error) another try, at most twice per job. Failures that say
something about the job itself (fit, filters, a closed posting) are left as they are.

It exits once nothing has been queued or running for 10 minutes, so whatever started it learns
the run is over. Its log is data/logs/keep-running.log.
"""

import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from job_agent import actions  # noqa: E402
from job_agent.tracker import Tracker  # noqa: E402
from job_agent.worker import DB_PATH  # noqa: E402

URL = "http://127.0.0.1:8770/"
LOG = ROOT / "data" / "logs" / "keep-running.log"
STATE = ROOT / "data" / "keep-running.json"
MAX_RETRIES = 2
IDLE_EXIT = 10 * 60
PASSING = re.compile(r"worker stopped|429|too many requests|timed? ?out|took more than|timeout|connection|"
                     r"network|overloaded|\b5\d\d\b|temporar|ECONNRESET|socket|Claude Code failed|"
                     r"Target page, context or browser has been closed|Browser closed|net::ERR", re.I)


def log(message: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as out:
        out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")


def up() -> bool:
    try:
        return urllib.request.urlopen(URL, timeout=10).status == 200
    except Exception:  # noqa: BLE001 - down, starting, or busy: counted as down.
        return False


def start_dashboard():
    out = (ROOT / "data" / "logs" / "dashboard.log").open("a")
    log("dashboard was down: starting it")
    return subprocess.Popen(["uv", "run", "job-agent", "dashboard"], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)


def retry_failed(tracker: Tracker, retries: dict) -> None:
    active = {t["job_id"] for t in tracker.tasks(5000) if t["kind"] == "prepare" and t["status"] in ("queued", "running", "waiting")}
    latest: dict[int, dict] = {}
    for task in tracker.tasks(5000):
        if task["kind"] == "prepare" and task["job_id"]:
            if task["job_id"] not in latest or task["id"] > latest[task["job_id"]]["id"]:
                latest[task["job_id"]] = task
    for job_id, task in latest.items():
        if job_id in active:
            continue
        job = tracker.get(job_id)
        if job is None:
            continue
        # Failed task, or a task that "finished" with the job failed for a passing reason.
        if task["status"] == "failed":
            why = task["result"] or ""
        elif job["status"] == "failed":
            why = job["reason"] or ""
        else:
            why = ""
        if not why or not PASSING.search(why) or job["status"] not in ("failed", "found"):
            continue
        tries = retries.get(str(job_id), 0)
        if tries >= MAX_RETRIES:
            continue
        if job["status"] == "failed":
            actions.requeue(tracker, job_id)
        tracker.add_task("prepare", job_id)
        retries[str(job_id)] = tries + 1
        log(f"retrying job {job_id} ({job['company']}), try {tries + 1}: {why.splitlines()[0][:140]}")


def main() -> None:
    tracker = Tracker(DB_PATH)
    retries = json.loads(STATE.read_text()) if STATE.exists() else {}
    down, idle_since, child = 0, time.time(), None
    log("started")
    while True:
        down = 0 if up() else down + 1
        if down >= 3 and (child is None or child.poll() is not None):
            child, down = start_dashboard(), 0
            time.sleep(30)
        retry_failed(tracker, retries)
        STATE.write_text(json.dumps(retries))
        busy = any(t["status"] in ("queued", "running", "waiting") and t["kind"] in ("prepare", "people", "link")
                   for t in tracker.tasks(5000))
        if busy:
            idle_since = time.time()
        elif time.time() - idle_since > IDLE_EXIT:
            counts = {}
            for job in tracker.all():
                counts[job["status"]] = counts.get(job["status"], 0) + 1
            log(f"queue empty for 10 minutes; done. Jobs: {counts}")
            print(f"Run finished. Jobs by status: {counts}")
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
