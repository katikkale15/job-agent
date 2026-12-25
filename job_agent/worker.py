"""The one process that owns the browser. The dashboard queues tasks; this runs them.

Playwright's sync API isn't thread-safe and Chrome locks its profile, so a
lock file guarantees a single worker. When a task needs you (a code, a
CAPTCHA), the question goes on the task row and the worker waits for your
reply from the dashboard.
"""

import fcntl
import html
import json
import os
import re
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

from . import config, stopping
from .llm import NOT_SET_UP, UsageLimit
from .tracker import Tracker

DB_PATH = config.DATA_DIR / "applications.db"
BROWSER_PROFILE = config.DATA_DIR / "browser-profile"
LOCK_PATH = config.DATA_DIR / "worker.lock"
ANSWER_TIMEOUT = 15 * 60
# While preparing, a question is usually a CAPTCHA or sign-in on a site the browser agent fills,
# and a long queue runs while you're away: a shorter wait, then the job waits as "needs you"
# (prepare it again when you're there) and the queue moves on.
PREPARE_ANSWER_TIMEOUT = 5 * 60


class Busy(RuntimeError):
    pass


@contextmanager
def browser_lock():
    """Held by whoever drives Chrome: the worker, or a CLI command."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = LOCK_PATH.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise Busy("Another job-agent process (the dashboard's worker?) is using the browser.") from None
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def running() -> bool:
    """Whether a worker (or a CLI command) holds the browser lock right now."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


class Context:
    """Shared by pipeline steps: settings, tracker, model, HTTP and browsers."""

    def __init__(self, settings, tracker: Tracker, require_model: bool = False,
                 profile_dir=None, headless_window: bool = False):
        from playwright.sync_api import sync_playwright

        from .browser import Headless
        from .llm import client
        from .sources import http

        self.settings, self.tracker = settings, tracker
        self.llm = client(settings)
        self.ask = None  # Set per task: how a step asks you something.
        if require_model and self.llm is None:
            raise SystemExit(NOT_SET_UP)
        self.http = http(polite=True)
        self.playwright = sync_playwright().start()
        self._owner, self._local = threading.current_thread(), threading.local()
        self._local.headless = Headless(self.playwright, settings.browser_channel)
        self._browser = None
        self.profile_dir = profile_dir or BROWSER_PROFILE
        self.headless_window = headless_window  # Tests only; real submits stay visible.

    @property
    def headless(self):
        """The headless browser of the calling thread. Playwright's objects work only on the thread
        that made them: a people search on its own lane once read pages with the worker's browser,
        and every prepare after it failed ("Cannot switch to a different thread")."""
        mine = getattr(self._local, "headless", None)
        if mine is None:
            from playwright.sync_api import sync_playwright

            from .browser import Headless

            mine = self._local.headless = Headless(sync_playwright().start(), self.settings.browser_channel)
        return mine

    def close_thread(self) -> None:
        """Close the calling thread's own headless browser (a lane's, as it stops)."""
        mine = getattr(self._local, "headless", None)
        if mine is not None and threading.current_thread() is not self._owner:
            self._local.headless = None
            try:
                mine.close()
            finally:
                mine.playwright.stop()

    def browser(self):
        """The visible Chrome window, opened the first time a submit needs it."""
        from .browser import Browser

        if self._browser is None:
            self._browser = Browser(self.profile_dir, self.settings.browser_channel,
                                    headless=self.headless_window, playwright=self.playwright)
        return self._browser

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            self.headless.close()
            self.http.close()
        finally:
            self.playwright.stop()


def run_task(task: dict, ctx: Context, log) -> str:
    tracker = ctx.tracker

    def ask(question: str) -> str:
        tracker.set_task(task["id"], status="waiting", question=question, answer=None)
        log(f"  waiting for you: {question}")
        wait = PREPARE_ANSWER_TIMEOUT if task["kind"] in ("prepare", "link") else ANSWER_TIMEOUT
        deadline = time.time() + wait
        while time.time() < deadline:
            row = tracker.task(task["id"])
            if row["answer"] is not None:
                tracker.set_task(task["id"], status="running", question=None)
                return row["answer"]
            time.sleep(1)
        tracker.set_task(task["id"], status="running", question=None)
        raise TimeoutError(f"No reply within {wait // 60} minutes.")

    ctx.ask = ask  # Agents inside a step (the explorer during prepare) ask through this task.
    handler = HANDLERS.get(task["kind"])
    if handler is None:
        raise ValueError(f"Unknown task {task['kind']!r}.")
    if task["kind"] in NEEDS_MODEL and ctx.llm is None:
        raise ValueError(NOT_SET_UP)
    return handler(task, ctx, log)


def _discover(task, ctx, log) -> str:
    from . import discover

    c = discover.run(ctx.llm, ctx.tracker, config.load_profile(), log)
    return (f"{c['postings']} postings found on job sites; {c['new_boards']} new company boards; "
            f"{c['new']} new jobs, {c['seen']} already known")


PREPARE_OUTCOMES = {"prepared": "Prepared", "filtered_out": "Not prepared", "closed": "Closed",
                    "failed": "Failed", "found": "Not prepared", "needs_you": "Needs you"}


TOP_PICK = "top pick, replacements left: "  # The arg of a job "Prepare top matches" queued.


def _prepare(task, ctx, log) -> str:
    """Prepare one job; the result says what happened and why (the job's reason). A top pick
    whose fit falls short is replaced by the next best match (twice at most), so "Prepare top 1"
    ends with one job ready rather than none."""
    arg = task["arg"] or ""
    left = int(arg[len(TOP_PICK):] or 0) if arg.startswith(TOP_PICK) else None
    status = step("prepare", "prepare")(task["job_id"], ctx, log, note="" if left is not None else arg)
    if status in ("prepared", "needs_you") and step("prepare", "wants_people")(ctx, task["job_id"]):
        ctx.tracker.add_task("people", task["job_id"])  # Alongside: the application is ready now.
    reason = (ctx.tracker.get(task["job_id"]) or {}).get("reason")
    said = PREPARE_OUTCOMES.get(status, status) + (f": {reason}" if reason else
                                                   ": ready for your review." if status == "prepared" else "")
    if left and status in ("filtered_out", "failed"):
        from . import actions

        picks, _ = actions.top_picks(ctx.tracker, ctx.settings, 1)
        if picks:
            ctx.tracker.add_task("prepare", picks[0]["id"], f"{TOP_PICK}{left - 1}")
            said += f" Trying the next match instead: {picks[0]['title']} at {picks[0]['company']}."
    return said


def _link(task, ctx, log) -> str:
    """A pasted link: name the job from its posting, then prepare it."""
    from . import links

    job = ctx.tracker.get(task["job_id"])
    if job["title"] == links.PLACEHOLDER and job["status"] == "found":
        ctx.tracker.move(job["id"], "found", "preparing", reason="Reading the link.")
        try:
            links.name(job, ctx, log)
        except stopping.Stopped:
            ctx.tracker.move(job["id"], "preparing", "found", reason="Stopped by you; prepare it again any time.")
            raise
        except Exception as error:
            ctx.tracker.move(job["id"], "preparing", "failed", reason=f"Couldn't read the link: {error}"[:1500])
            raise
        ctx.tracker.move(job["id"], "preparing", "found", reason=None)
    return _prepare(task, ctx, log)


def _refresh(task, ctx, log) -> str:
    from . import matching, sources

    # From Get started: rank what the lists hold at once, alongside reading the company boards,
    # so your first matches show in under a minute; then again for what the boards added.
    rank = (lambda: ctx.tracker.add_task("score_matches")) if task["arg"] == "rank" else None
    counts = sources.refresh(ctx.tracker, config.load_profile(), boards=True, log=log,
                             progress=lambda text: ctx.tracker.set_task(task["id"], result=text), lists_read=rank)
    matching.keyword_rank(ctx.tracker, config.load_profile())  # Free; the model ranks only the best of these.
    if rank:
        rank()
    return (f"{counts['new']} new, {counts['closed']} closed, {counts['seen']} already known; "
            f"{counts['skipped']} outside your search not kept")


def _sync_profile(task, ctx, log) -> str:
    from . import profile_sync, sources

    said = "Profile updated from your resume. " + " ".join(profile_sync.sync(ctx.llm, log))
    # Your education decides the degree filter. A new user's first jobs are found before the
    # resume is accepted, so they're filtered again now that it's known.
    moved = sources.apply_filters(ctx.tracker, config.load_profile())
    return said + (f" {moved} job(s) set aside by your filters." if moved else "")


def _merge_resumes(task, ctx, log) -> str:
    from . import resumes

    proposal = resumes.propose(log=log, llm=ctx.llm)
    return f"Proposed master resume ready for review ({len(proposal['kept'])} line(s) kept from older versions)."


def _import_resume(task, ctx, log) -> str:
    from . import resumes

    details = resumes.parse(ctx.llm, Path(task["arg"]), log)
    return f"Read {details['source']} (content through {details['latest_date']})."


def _redraft(task, ctx, log) -> str:  # arg: {"people": [ids], "note": "what to change"}
    import json

    from . import people

    request = json.loads(task["arg"] or "{}")
    return people.redraft(task["job_id"], ctx, request.get("people") or [], request.get("note", ""), log)


def _score_matches(task, ctx: Context, log) -> str:
    from . import matching

    if ctx.llm is None:
        raise ValueError(NOT_SET_UP)
    result = matching.score(ctx.llm, ctx.tracker, log=log)
    return (f"Ranked {result['scored']} job(s) with the model; {result['remaining']} not yet "
            "(they keep their keyword score).")


def step(module: str, name: str):
    """A pipeline function, imported when first used (the dashboard imports this module too)."""
    import importlib

    return getattr(importlib.import_module(f".{module}", __package__), name)


# Every kind of task the dashboard and the assistant queue, and what runs it.
def _salaries(task, ctx, log) -> str:
    """Read the postings of New jobs on the coded sites (no model: their APIs, a second apart) for
    what they pay. arg: how many, best ranked first (default 150)."""
    from . import matching, salary, systems

    limit = int(task["arg"] or 150)
    jobs = [j for j in ctx.tracker.with_status("found") if j["ats"] in systems.SUPPORTED
            and "salary" not in json.loads(j["details"] or "{}") and not json.loads(j["details"] or "{}").get("no_salary")]
    jobs.sort(key=lambda j: -(matching.ranking_score(j)[0] or 0))
    found = read = 0
    for job in jobs[:limit]:
        stopping.check()
        system = systems.adapter(job["ats"])
        try:
            board, key = system.resolve(ctx.http, job)
            posting = system.fetch(ctx.http, board, key) if board and key else None
        except Exception as problem:  # noqa: BLE001 - one posting that won't load isn't the task's failure.
            log(f"  {job['company']}: {str(problem)[:100]}")
            continue
        if not posting:
            continue
        read += 1
        text = re.sub(r"<[^>]+>", " ", html.unescape(posting.get("html") or ""))
        pay = salary.find(html.unescape(text), posting.get("data"))
        ctx.tracker.merge_details(job["id"], **({"salary": pay} if pay else {"no_salary": True}))
        found += bool(pay)
        ctx.tracker.set_task(task["id"], result=f"Read {read} of {min(limit, len(jobs))} postings; {found} state pay.")
        time.sleep(1)  # Workday answers 429 to a quick run of requests.
    return f"Read {read} postings; {found} state what they pay."


HANDLERS = {
    "discover": _discover, "refresh": _refresh, "sync_profile": _sync_profile,
    "merge_resumes": _merge_resumes, "import_resume": _import_resume, "redraft": _redraft,
    "score_matches": _score_matches, "salaries": _salaries,
    "prepare": _prepare,  # arg: a note on what to change, for a redo.
    "link": _link,
    "draft": lambda task, ctx, log: step("prepare", "draft_missing")(task["job_id"], ctx, log),
    "render": lambda task, ctx, log: step("prepare", "render")(task["job_id"], ctx, log),
    "letter": lambda task, ctx, log: step("prepare", "add_letter")(task["job_id"], ctx, log),
    "people": lambda task, ctx, log: step("people", "refresh")(task["job_id"], ctx, log),
    "first_read": lambda task, ctx, log: step("first_read", "again")(task["job_id"], ctx, log),
    "submit": lambda task, ctx, log: step("submit", "submit")(task["job_id"], ctx, ctx.ask, log),
}
NEEDS_MODEL = ("sync_profile", "import_resume", "first_read", "link")


# Tasks with lanes of their own: they never open the browser, so they run alongside the
# others, one at a time per lane. A prepare needn't wait for a long ranking, or for a
# refresh (on the class platform reading every company board took over 15 minutes, most
# of a session).
LANES = (("score_matches",), ("refresh", "discover", "salaries"), ("people",))
OWN_LANE = tuple(kind for kinds in LANES for kind in kinds)


PAUSE_SECONDS = 20 * 60  # After a usage limit: how long until Claude is asked again.
_paused_until = [0.0]


def paused() -> bool:
    """Waiting out your Claude plan's usage limit: no task is started meanwhile."""
    return time.time() < _paused_until[0]


def finish(task: dict, ctx: Context, log, work) -> None:  # work(task) -> the task's result
    """Run one task and record how it ended. One task's failure, even a missing file
    (config raises SystemExit), never stops the loop that runs it."""
    tracker = ctx.tracker
    stopping.watch(lambda: tracker.stop_asked(task["id"]))
    try:
        tracker.set_task(task["id"], status="done", result=str(work(task))[:2000])
    except stopping.Stopped:
        log(f"Task {task['id']} stopped at your request")
        tracker.set_task(task["id"], status="stopped", result="Stopped by you.")
    except UsageLimit as error:
        # The plan's window resets in minutes to hours: the task goes back to the front of the queue
        # (it keeps its place) and nothing starts until the pause ends, so a long run continues on its own.
        _paused_until[0] = time.time() + PAUSE_SECONDS
        again = time.strftime("%H:%M", time.localtime(_paused_until[0]))
        log(f"Task {task['id']}: Claude usage limit ({str(error)[:160]}); waiting until {again}")
        local = getattr(getattr(ctx, "llm", None), "local", None)
        if local is not None:  # Nothing runs until Claude is back: free the memory the local model holds.
            unloaded = local.unload()
            if unloaded:
                log(f"  unloaded {', '.join(unloaded)} from Ollama until Claude is back")
        tracker.set_task(task["id"], status="queued",
                         result=f"Waiting: your Claude plan's usage limit was reached. Trying again at {again}.")
    except (Exception, SystemExit) as error:  # noqa: BLE001 - reported on the task, like any other.
        log(traceback.format_exc())
        tracker.set_task(task["id"], status="failed", result=f"{type(error).__name__}: {error}"[:2000])


def lane(ctx: Context, log, stop: threading.Event, kinds: tuple[str, ...] = LANES[0]) -> None:
    def work(task):
        if task["kind"] in NEEDS_MODEL and ctx.llm is None:
            raise ValueError(NOT_SET_UP)
        # The handler directly, not run_task: that sets ctx.ask, the way a prepare's agent
        # asks you things, and it must stay pointed at the prepare's task.
        return HANDLERS[task["kind"]](task, ctx, log)

    try:
        while not stop.is_set():
            task = None if paused() else ctx.tracker.claim_task(kinds=kinds)
            if task is None:
                stop.wait(1)
                continue
            log(f"Task {task['id']}: {task['kind']} (alongside other tasks)")
            finish(task, ctx, log, work)
    finally:
        if hasattr(ctx, "close_thread"):  # Tests run lanes with a stand-in context.
            ctx.close_thread()


def prepare_lanes() -> int:
    """Extra prepares run side by side (JOB_AGENT_PREPARE_LANES, default 3; 0 for one at a time).
    Only jobs on a coded system: they read pages in the lane's own headless browser. Jobs the
    browser agent fills use the one visible window, so they stay on the main loop."""
    try:
        return max(0, min(8, int(os.environ.get("JOB_AGENT_PREPARE_LANES", "3"))))
    except ValueError:
        return 3


def fast_lane(ctx: Context, log, stop: threading.Event) -> None:
    from . import systems

    try:
        while not stop.is_set():
            task = None if paused() else ctx.tracker.claim_task(kinds=("prepare",), ats=tuple(systems.SUPPORTED))
            if task is None:
                stop.wait(2)
                continue
            log(f"Task {task['id']}: prepare job {task['job_id']} (alongside other prepares)")
            # The handler directly, not run_task: ctx.ask stays with the main loop's task (only the
            # browser agent asks while preparing, and it runs there).
            finish(task, ctx, log, lambda claimed: HANDLERS["prepare"](claimed, ctx, log))
    finally:
        ctx.close_thread()


def serve(settings, log=print, idle_exit: float | None = None) -> None:
    """Run queued tasks until stopped (or until idle for `idle_exit` seconds)."""
    with browser_lock():
        tracker = Tracker(DB_PATH)
        for note in tracker.recover():
            log(f"Recovered: {note}")
        ctx = Context(settings, tracker)
        stop = threading.Event()
        sides = [threading.Thread(target=lane, args=(ctx, log, stop, kinds), daemon=True) for kinds in LANES]
        sides += [threading.Thread(target=fast_lane, args=(ctx, log, stop), daemon=True) for _ in range(prepare_lanes())]
        # People searches follow every prepare: a second lane keeps them from piling up behind.
        sides += [threading.Thread(target=lane, args=(ctx, log, stop, ("people",)), daemon=True)]
        for side in sides:
            side.start()
        idle_since = time.time()
        parent = os.getppid()
        try:
            while True:
                if os.getppid() != parent:  # The dashboard that started this worker is gone.
                    log("The dashboard stopped; the worker stops too.")
                    return
                task = None if paused() else tracker.claim_task(exclude=OWN_LANE)
                if task is None:
                    busy = any(t["kind"] in OWN_LANE and t["status"] in ("queued", "running")
                               for t in tracker.tasks(10))
                    if busy:
                        idle_since = time.time()
                    if idle_exit is not None and time.time() - idle_since > idle_exit:
                        return
                    time.sleep(1)
                    continue
                label = f"{task['kind']}" + (f" job {task['job_id']}" if task["job_id"] else "")
                log(f"Task {task['id']}: {label}")
                finish(task, ctx, log, lambda claimed: run_task(claimed, ctx, log))
                idle_since = time.time()
        finally:
            stop.set()
            for side in sides:
                side.join(timeout=5)
            ctx.close()
