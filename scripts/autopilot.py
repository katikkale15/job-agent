"""Run the application pipeline unattended: `uv run python scripts/autopilot.py`.

The one process that acts on the queue (so nothing races with it), once a minute:
- refresh: reads the job lists and boards once a day (new postings are the supply);
- prepare: when nothing is being prepared, queues the best-ranked jobs that pass the free gate
  (actions.top_picks: coded systems only, hard title rules, companies that refused sponsorship);
- draft: a Workday job that stopped at new questions gets its answers drafted (3 a day at most);
- send: a prepared job on a coded system (Workday, Greenhouse, Lever, Ashby) with nothing missing,
  no contradiction and no menu heading picked as an answer is approved and submitted. A job sent
  4 times in a day without going through is left for you.
Anything on other systems, and anything needing you (codes, accounts, CAPTCHAs), waits for you.
The dashboard must be running. Log: data/logs/autopilot.log.
"""

import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from job_agent import actions, audit, config, llm as models, packets  # noqa: E402
from job_agent.config import Settings  # noqa: E402
from job_agent.tracker import Tracker  # noqa: E402
from job_agent.worker import DB_PATH  # noqa: E402

URL = "http://127.0.0.1:8770"
LOG = ROOT / "data" / "logs" / "autopilot.log"
CODED = ("workday", "greenhouse", "lever", "ashby")
MENU = re.compile(r"^(all|partial list.*|no items\.?)$", re.I)
BATCH = 10           # prepares queued at a time
DRAFTS_PER_DAY = 3   # per job: a form that keeps asking is left for you
SENDS_PER_DAY = 4    # per job


def log(text: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as out:
        out.write(f"{datetime.now():%m-%d %H:%M} {text}\n")


def since(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def active(t, kind: str) -> int:
    return t.db.execute("SELECT count(*) FROM tasks WHERE kind = ? AND status IN ('queued','running','waiting')",
                        (kind,)).fetchone()[0]


def submit(ids: list[int]) -> None:
    page = urllib.request.urlopen(f"{URL}/queue", timeout=10).read().decode()
    token = re.search(r'name=token value="([^"]+)"', page).group(1)
    data = urllib.parse.urlencode({"token": token, "ids": ",".join(map(str, ids))}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(f"{URL}/submit", data=data), timeout=20)
    except urllib.error.HTTPError as error:
        if error.code not in (302, 303):
            raise


def refresh(t) -> None:
    last = t.db.execute("SELECT max(created_at) FROM tasks WHERE kind = 'refresh'").fetchone()[0]
    if not active(t, "refresh") and (not last or last < since(20)):
        t.add_task("refresh", arg="rank")
        log("refresh queued")


def prepare(t, settings) -> None:
    if active(t, "prepare"):
        return
    picks, _ = actions.top_picks(t, settings, BATCH)
    for job in picks:
        t.add_task("prepare", job["id"])
    if picks:
        log("prepare " + ", ".join(f'{j["company"]} ({j["id"]})' for j in picks))


def draft(t) -> None:
    rows = t.db.execute("""
        SELECT j.id, j.company FROM jobs j WHERE j.status = 'needs_you' AND j.reason LIKE '%new question(s)%'
          AND coalesce((SELECT max(id) FROM tasks d WHERE d.job_id = j.id AND d.kind = 'draft'), 0)
              < coalesce((SELECT max(id) FROM tasks s WHERE s.job_id = j.id AND s.kind = 'submit'), 0)
          AND NOT EXISTS (SELECT 1 FROM tasks q WHERE q.job_id = j.id AND q.status IN ('queued','running','waiting'))
          AND (SELECT count(*) FROM tasks d WHERE d.job_id = j.id AND d.kind = 'draft' AND d.created_at > ?) < ?
    """, (since(24), DRAFTS_PER_DAY)).fetchall()
    for row in rows:
        t.add_task("draft", row["id"])
        log(f"draft {row['company']} ({row['id']})")


def ready(job, profile) -> bool:
    packet = packets.load(job)
    if packet is None or packets.missing(packet) or packets.consistency(packet, profile):
        return False
    return not any(isinstance(a.get("value"), str) and MENU.match(a["value"].strip()) for a in packet["answers"])


def audited(t, job, profile, model) -> bool:
    """The audit's verdict (job_agent/audit.py): rules, then a second model on every answer.
    A flagged application is held for you with the reasons; an unchanged one isn't re-read."""
    packet = packets.load(job)
    details = __import__("json").loads(job["details"] or "{}")
    problems, record = audit.check(packet, config.for_job(profile, job), model, details.get("audit"))
    t.merge_details(job["id"], audit=record)
    if problems:
        reason = "Held by the audit: " + " ".join(problems)[:900]
        if job["status"] == "needs_you":
            t.move(job["id"], "needs_you", "prepared", reason=reason)
        else:
            t.update(job["id"], reason=reason)
        log(f"held {job['company']} ({job['id']}): {problems[0][:160]}")
        return False
    return True


def send(t, settings, profile) -> None:
    rows = t.db.execute(f"""
        SELECT j.* FROM jobs j
        WHERE j.ats IN ({",".join("?" * len(CODED))})
          AND (j.status = 'prepared' AND coalesce(j.reason, '') NOT LIKE 'Apply yourself%'
               AND coalesce(j.reason, '') NOT LIKE 'Held by the audit%'
               OR j.status = 'needs_you' AND j.reason LIKE '%new question(s)%'
                  AND (SELECT max(id) FROM tasks d WHERE d.job_id = j.id AND d.kind = 'draft' AND d.status = 'done')
                      > coalesce((SELECT max(id) FROM tasks s WHERE s.job_id = j.id AND s.kind = 'submit'), 0))
          AND NOT EXISTS (SELECT 1 FROM tasks q WHERE q.job_id = j.id AND q.status IN ('queued','running','waiting'))
          AND (SELECT count(*) FROM tasks s WHERE s.job_id = j.id AND s.kind = 'submit' AND s.created_at > ?) < ?
    """, (*CODED, since(24), SENDS_PER_DAY)).fetchall()
    sent = []
    for row in rows:
        job = t.get(row["id"])
        if not ready(job, profile) or not audited(t, job, profile, MODEL):
            continue
        try:
            if job["status"] == "needs_you":
                t.move(job["id"], "needs_you", "prepared")
            actions.approve(t, settings, job["id"])
            sent.append(job["id"])
        except Exception as error:  # noqa: BLE001 - a cap or a change meanwhile: next time.
            if "cap reached" not in str(error):
                log(f"not sent {job['company']} ({job['id']}): {str(error)[:120]}")
    if sent:
        submit(sent)
        log(f"sent {sent}")


MODEL = None


def main() -> None:
    global MODEL
    MODEL = models.client(Settings.from_env())
    log("started")
    while True:
        try:
            t, settings = Tracker(DB_PATH), Settings.from_env(require_model=False)
            profile = config.load_profile()
            refresh(t)
            prepare(t, settings)
            draft(t)
            send(t, settings, profile)
        except Exception as error:  # noqa: BLE001 - keep going; the dashboard may be restarting.
            log(f"error: {str(error)[:200]}")
        time.sleep(60)


if __name__ == "__main__":
    main()
