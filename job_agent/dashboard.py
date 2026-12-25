"""Local dashboard at http://127.0.0.1:<port>: today, the assistant chat, approval queue, jobs.

It only reads the database and queues tasks; the worker process it starts
does the browsing. Any website you visit can send requests to 127.0.0.1, so
every request must carry the right Host, and every change must come from
this page's own origin with this session's token.
"""

import difflib
import html
import json
import re
import secrets
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from email.parser import BytesParser
from email.policy import default as email_policy

from . import (actions, answers, claude_login, config, first_read, history, matching, packets, people, resumes, salary, sources,
               stopping, strategy, systems, trace)
from . import llm as llm_models
from .chat import ChatStore, Turns
from .tracker import OUTCOMES, Tracker, utc_days_ago
from .worker import DB_PATH

LOG_PATH = config.DATA_DIR / "logs" / "worker.log"
STATIC = Path(__file__).parent / "static"
# The page's style and scripts, served from static/ at these addresses.
ASSETS = {"/style.css": "dashboard.css", "/live.js": "live.js", "/people.js": "people.js", "/copy.js": "copy.js",
          "/trace.js": "trace.js", "/assistant/chat.js": "chat.js"}
QUEUE = ("prepared", "needs_you", "approved", "submitting")
PREPARES = ("prepare", "link")  # Task kinds that prepare a job (link: from a pasted link).
ORDER = ("found", "preparing", "prepared", "needs_you", "approved", "submitting", "submitted",
         "filtered_out", "failed", "rejected", "skipped", "closed")
# What each status is called on the page: the stored names are for code.
STATUS_WORDS = {
    "found": "New", "preparing": "Preparing", "prepared": "Ready for review", "needs_you": "Needs you",
    "approved": "Approved", "submitting": "Sending", "submitted": "Applied", "filtered_out": "Set aside",
    "failed": "Couldn't finish", "rejected": "Dropped", "skipped": "Not interested", "closed": "Posting closed",
    # Background tasks.
    "queued": "Waiting to start", "running": "Running", "stopping": "Stopping", "waiting": "Needs your answer",
    "done": "Done", "stopped": "Stopped",
}


def say(status: str) -> str:
    return STATUS_WORDS.get(status, status.replace("_", " "))


def pay_tag(job: dict, long: bool = False) -> str:
    """What the job pays, when its posting or list says ("$40–50/hr"); nothing when unknown."""
    pay = json.loads(job["details"] or "{}").get("salary")
    if not pay:
        return ""
    said = f' title="As the posting says: {esc(pay.get("text", ""))}"'
    return f'<span class="tag pay"{said}>{esc(salary.short(pay))}</span>' + (" · " if long else " ")


def pill(status: str) -> str:
    return f'<span class="pill {esc(status)}">{esc(say(status))}</span>'

# A briefcase with a spark: the app's mark, inline so the page loads nothing else.
LOGO = ('<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="7" width="18" height="13" rx="2.5"/>'
        '<path d="M9 7V5.5A1.5 1.5 0 0 1 10.5 4h3A1.5 1.5 0 0 1 15 5.5V7"/><path d="M3 13h18"/></svg>')



def esc(value) -> str:
    return html.escape("" if value is None else str(value))


class Dashboard:
    def __init__(self, settings, port: int):
        self.settings, self.port = settings, port
        self.tracker = Tracker(DB_PATH)
        self.token = secrets.token_urlsafe(24)
        self.worker: subprocess.Popen | None = None
        from .llm import client

        llm = client(settings)
        self.backend = None if llm is None else type(llm).__name__  # ClaudeCode or AnthropicAPI
        self.model = llm.model if llm else ""  # Set only when CLAUDE_MODEL forces one model.
        self.plan = llm.plan() if llm else {}  # Task -> (model, effort)
        self._missing: bool | None = None  # Tests set llm_missing directly.
        self.tray_seen = 0  # Failed tasks up to this id are hidden from the tray ("Hide failures").
        self.chats = ChatStore(DB_PATH)
        self.chats.recover()
        self.turns = Turns(self.chats, self.tracker, settings, lambda: self.ensure_worker())

    @property
    def llm_missing(self) -> bool:
        """No usable connection: none set up, or Claude Code isn't signed in."""
        if self._missing is not None:
            return self._missing
        if self.backend == "ClaudeCode":
            return not claude_login.status()["loggedIn"]
        return self.backend is None

    @llm_missing.setter
    def llm_missing(self, value: bool) -> None:
        self._missing = value

    @property
    def connection(self) -> str:
        if self.backend == "AnthropicAPI":
            return "Anthropic API" + (f" · {self.model}" if self.model else "")
        if self.backend == "ClaudeCode":
            info = claude_login.status()
            if not info["loggedIn"]:
                return "Claude: not signed in"
            # The plan only: the header shows on every page (and in screenshots); the Connect page has the email.
            return claude_login.describe({**info, "email": ""}) + (f" · {self.model}" if self.model else "")
        return "Claude not connected"

    def ensure_worker(self) -> None:
        if self.worker and self.worker.poll() is None:
            return
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        log = LOG_PATH.open("a", encoding="utf-8")
        self.worker = subprocess.Popen([sys.executable, "-m", "job_agent.cli", "worker"],
                                       cwd=config.ROOT, stdout=log, stderr=subprocess.STDOUT)

    def stop_worker(self) -> None:
        if self.worker and self.worker.poll() is None:
            self.worker.terminate()
            try:
                self.worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.worker.kill()




# The menu in two groups: the daily path (find, review, track) and, set apart, what you set up
# once and come back to rarely. Same pages and addresses as before; only the order and weight changed.
NAV_DAILY = [("/", "Today"), ("/status", "Status"), ("/jobs", "Ranked jobs"), ("/queue", "To review"),
             ("/applications", "Applications"), ("/assistant", "Assistant")]
NAV_SETUP = [("/search", "Search"), ("/resumes", "Resumes"), ("/profile", "Profile"), ("/activity", "Activity"),
             ("/how", "How it works")]
NAV = NAV_DAILY + NAV_SETUP


def nav_counts(app: "Dashboard") -> dict:
    """Small counts beside menu items: what's waiting on you, and what's ready to review."""
    try:
        rows = dict(app.tracker.db.execute(
            "SELECT status, COUNT(*) FROM jobs WHERE status IN ('prepared','needs_you','approved') GROUP BY status").fetchall())
        asked = app.tracker.db.execute("SELECT COUNT(*) FROM tasks WHERE status = 'waiting'").fetchone()[0]
    except Exception:  # noqa: BLE001 - a count is decoration; the page still renders.
        return {}
    return {"/": (asked, "bad", "question(s) waiting for you") if asked else None,
            "/queue": ((rows.get("prepared", 0) + rows.get("needs_you", 0)), "", "ready to review or answer")
            if rows.get("prepared", 0) + rows.get("needs_you", 0) else None}


def labeler(items: list[dict], profile: dict | None = None):
    """A question's label, told apart from others with the same wording: an education row by the
    degree it's for, others by their choices (a form once asked "select the combination that
    matches your results" four times)."""
    from collections import Counter

    counts = Counter(a["label"] for a in items)
    seen = Counter()

    def label(a: dict) -> str:
        degree = answers.education_row(a, profile or {})
        if degree:
            return f'{a["label"]} · {degree}'
        if counts[a["label"]] < 2:
            return a["label"]
        options = a.get("options") or []
        if 1 < len(options) <= 6:
            return f'{a["label"]} ({" / ".join(map(str, options))})'
        seen[a["key"]] = seen.get(a["key"]) or len(seen) + 1
        return f'{a["label"]} (#{seen[a["key"]]})'
    return label


def joined(items: list[str]) -> str:
    """Notes joined into one line, without the ".;" of notes that end in a period."""
    return "; ".join(i.strip().rstrip(".;") for i in items if i.strip()) + ("." if items else "")


def layout(app: Dashboard, active: str, body: str, flash: str = "", refresh: bool = False,
           title: str = "") -> bytes:
    """A page: the header with `active` highlighted, then `body`. `title` names the browser tab
    (default: the page's name in the menu)."""
    counts = nav_counts(app)

    def item(h, t):
        badge = counts.get(h)
        tag = f'<span class="badge {badge[1]}" title="{badge[0]} {badge[2]}">{badge[0]}</span>' if badge else ""
        return f'<a href="{h}" class="{"on" if h == active else ""}">{t}{tag}</a>'
    nav = ("".join(item(h, t) for h, t in NAV_DAILY) + '<span class=navsep></span><span class=setup>'
           + "".join(item(h, t) for h, t in NAV_SETUP) + "</span>")
    title = title or dict(NAV).get(active, "")
    chip = (f'<a class="chip" href="/connect"><span class="dot {"off" if app.llm_missing else "on"}"></span>'
            f'{esc(app.connection)}</a>')
    steps = setup_steps(app)
    if not steps[-1]["done"]:  # Until your first application, the way back to Get started,
        # beside the connection as a dot only (it's a step there), so the header stays one line.
        chip = (f'<a class="chip start-chip" href="/setup">Getting started {sum(s["done"] for s in steps)}/'
                f'{len(steps)}</a><a class="chip" href="/connect" title="{esc(app.connection)}"><span class="dot '
                f'{"off" if app.llm_missing else "on"}"></span></a>')
    # A page with work running updates itself in place (live.js), never by reloading.
    live = ' data-live' if refresh else ""
    banner = start_here(app, active)
    note = f'<div class="flash">{esc(flash)}</div>' if flash else ""
    # The class platform serves pages with "Referrer-Policy: no-referrer", so a form POST carried no
    # Referer and the platform refused it as cross-origin (FORBIDDEN). Pages may name themselves to
    # themselves: the same posts then went through every time, live and in a local stand-in.
    return (f"<!doctype html><html><head><meta charset=utf-8><meta name=referrer content=same-origin><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><meta name=color-scheme content='light dark'>"
            f"<title>{esc(title + ' · ' if title else '')}Job Agent</title><style>{FIRST_PAINT}</style>"
            f"<link rel=stylesheet href=/style.css></head><body{live}{' class=assistant' if active == '/assistant' else ''}><header>"
            f'<a class="brand" href="/"><span class="logo">{LOGO}</span>Job Agent</a><nav>{nav}</nav>{chip}</header>'
            f"<main>{banner}{note}{body}</main>{tray(app)}<script src=/live.js></script></body></html>").encode()


# The page's background before the stylesheet arrives, so moving between pages never flashes white.
FIRST_PAINT = "html{background:#f6f7fb}@media (prefers-color-scheme:dark){html{background:#0b0d14}}"



def start_here(app: Dashboard, active: str) -> str:
    """A warning on every page when the model isn't connected (Get started has its own step for it)."""
    if app.llm_missing and active not in ("/connect", "/setup"):
        return ('<div class="flash bad"><b>Claude isn\'t connected yet.</b> '
                '<a href="/connect">Connect Claude</a> to rank jobs and prepare applications.</div>')
    return ""


def quiet(html_form: str) -> str:
    """A secondary action drawn as a quiet button."""
    return html_form.replace("<button class=\"\">", '<button class="quiet">', 1)


def form(app: Dashboard, action: str, button: str, fields: dict | None = None,
         primary: bool = False, extra: str = "") -> str:
    hidden = "".join(f'<input type=hidden name="{esc(k)}" value="{esc(v)}">'
                     for k, v in (fields or {}).items())
    return (f'<form method=post action="{action}" style="display:inline">'
            f'<input type=hidden name=token value="{app.token}">{hidden}{extra}'
            f'<button class="{"primary" if primary else ""}">{esc(button)}</button></form>')


# ----- pages ----------------------------------------------------------------


TASK_LABELS = {
    "match_scores": "Ranking job titles", "resume_markdown": "Reading resume PDFs",
    "resume_facts": "Profile facts from your resume", "research": "Company research (agent)",
    "assistant": "Assistant chat (default; pick per chat)", "fit": "Fit check on the full posting", "tailored_resume": "Tailored resume",
    "cover_letter": "Cover letter", "form_answers": "Application answers and essays",
    "explore": "Filling unfamiliar forms (agent)", "people": "Finding people to contact (agent)",
    "outreach": "Emails and LinkedIn notes to them", "web_search": "Web searches (when no search key is set)",
    "discover": "Discovering companies on job sites", "ats_keywords": "ATS keywords of a posting (job-agent ats)",
}
MODEL_NAMES = {"claude-haiku-5-5": "Haiku 5.5", "claude-sonnet-5-5": "Sonnet 5.5", "claude-opus-5-5": "Opus 5.5"}


def models_card(app: Dashboard) -> str:
    """Which model and effort each task uses: lighter models for bulk work, Opus for what employers see."""
    if not app.plan:
        return ""
    rows = "".join(f"<tr><td>{TASK_LABELS.get(task, task)}</td><td><b>{esc(MODEL_NAMES.get(model, model))}</b></td>"
                   f"<td class=muted>{effort}</td></tr>"
                   for task, (model, effort) in sorted(app.plan.items(), key=lambda kv: (kv[1][0], kv[0])))
    how = ("<code>CLAUDE_MODEL</code> is set, so every task uses it." if app.model else
           "Bulk work goes to lighter models; what decides whether you apply, and what employers read, gets Opus. "
           "Change a tier with <code>CLAUDE_MODEL_LIGHT</code>, <code>_STANDARD</code> or <code>_BEST</code> in "
           "<code>.env</code>, or use one model everywhere with <code>CLAUDE_MODEL</code>.")
    return (f'<div class=card><h2>Which model does what</h2><p class=muted>{how}</p>'
            f'<table><tr><th>Task</th><th>Model</th><th>Effort</th></tr>{rows}</table></div>')


def page_connect(app: Dashboard, flash: str) -> bytes:
    """Connect Claude: your Claude Code sign-in (your plan), or an API key."""
    if app.backend == "AnthropicAPI":
        body = f"""<h1>Connect Claude</h1>
    <div class=card><h2><span class="dot on" style="display:inline-block;margin-right:8px"></span>Connected with an
    Anthropic API key</h2><p class=muted>Billed per token by Anthropic, with a
    spending cap of ${app.settings.spend_cap_usd:.2f} per run (<code>SPEND_CAP_USD</code>). To use your Claude plan
    instead, set <code>MODEL_BACKEND=claude-code</code> in <code>.env</code> and restart.</p></div>
    {models_card(app)}"""
        return layout(app, "/connect", body, flash)
    body = f"""<h1>Connect Claude</h1>
    <div class=card>{connect_state(app)}</div>
    {models_card(app)}
    <div class=card><h2>Prefer an API key?</h2><p class=muted style="margin:0">Put
    <code>MODEL_BACKEND=anthropic</code> and <code>ANTHROPIC_API_KEY=…</code> in <code>.env</code> (or sign in with
    Anthropic's <code>ant auth login</code>) and restart. Billed per token, with <code>SPEND_CAP_USD</code> per run.
    Job Agent is a personal tool: use your own account or key on your own computer.</p></div>"""
    return layout(app, "/connect", body, flash)


def connect_state(app: Dashboard, back: str = "") -> str:
    """Your Claude Code sign-in and the steps to sign in; `back` is the page the forms return to."""
    fields = {"next": back} if back else {}
    hidden = f'<input type=hidden name=next value="{esc(back)}">' if back else ""
    info = claude_login.status(fresh=True)
    login = claude_login.current()
    if not info["installed"]:
        state = """<h2><span class="dot off" style="display:inline-block;margin-right:8px"></span>Claude Code isn't
        installed</h2><p class=muted>Job Agent reaches Claude through Claude Code, signed in with your own Claude
        account. Install it (<a href="https://code.claude.com/docs/en/setup" target=_blank>instructions</a>), then
        reload this page.</p>"""
    elif info["loggedIn"]:
        state = (f'<h2><span class="dot on" style="display:inline-block;margin-right:8px"></span>Connected to '
                 f'{esc(claude_login.describe(info))}</h2><p class=muted>Each model request runs Claude Code headless '
                 f'with your sign-in: a fresh, unsaved session with its own tools off. Usage counts against your '
                 f'Claude plan; nothing is billed per token.</p>'
                 + form(app, "/connect/logout", "Sign out of Claude Code", fields))
    else:
        waiting = login is not None and login.running and login.url
        step2 = (f'<li>Approve on the Claude page (<a href="{esc(login.url)}" target=_blank>open it again</a>) '
                 f'and copy the code it shows.</li><li>Paste the code here:'
                 f'<form method=post action="/connect/code" class="row code">'
                 f'<input type=hidden name=token value="{app.token}">'
                 f'{hidden}'
                 f'<input type=text name=code required autofocus placeholder="Code from the Claude page" '
                 f'style="max-width:420px"><button class=primary>Connect</button></form></li>'
                 if waiting else
                 '<li>Approve on the Claude page and copy the code it shows.</li><li>Paste the code here.</li>')
        state = (f'<h2><span class="dot off" style="display:inline-block;margin-right:8px"></span>Not signed in'
                 f'</h2><p class=muted>Sign in with your Claude account (Pro or Max) to use your plan. No API key.'
                 f'</p><ol class=steps><li class="{"done" if waiting else ""}">'
                 + (form(app, "/connect/start", "Sign in with Claude", fields, primary=True) if not waiting else
                    "A Claude sign-in page opened in your browser.")
                 + f'</li>{step2}</ol>')
    return state

# What each background task is, in words (tasks are stored by kind).
TASK_NAMES = {
    "refresh": "Refresh job lists", "discover": "Discover companies", "score_matches": "Rank jobs",
    "prepare": "Prepare", "link": "Prepare from a link", "draft": "Draft missing answers", "render": "Typeset again", "letter": "Write a cover letter",
    "people": "Find people to contact", "redraft": "Redraft messages", "submit": "Submit",
    "first_read": "Hiring manager's first read",
    "sync_profile": "Update profile from resume", "merge_resumes": "Merge resumes", "import_resume": "Read a resume PDF",
}


# A failed task's error, said plainly, with what to do about it: (pattern, what happened, what to do).
ERRORS = [
    (r"No (Claude|model) connection|not signed in|log ?in|auth", "The model isn't connected or signed in.",
     "Sign in again on the Connect page, then try again."),
    (r"spending cap|SPEND_CAP", "This run reached its spending cap.", "Raise SPEND_CAP_USD or try again later."),
    (r"usage limit|rate.?limit|\b429\b|Too Many Requests|overloaded",
     "The model or the site is limiting requests for now.", "Wait a few minutes, then try again."),
    (r"net::ERR_|network problem|timed? ?out|Timeout|connection|socket",
     "A network problem on the way to the site.", "Trying again is safe; it usually works the second time."),
    (r"Couldn't read (this posting|a job posting)|signed in", "The posting couldn't be read.",
     "Open the posting yourself to check it's still up."),
]


def plain_error(text: str) -> tuple[str, str]:
    """(what happened, what to do) for a task's error text."""
    text = re.sub(r"^\w+(Error|Exception|Exit): ", "", (text or "").strip()).split("\n")[0]
    for pattern, happened, todo in ERRORS:
        if re.search(pattern, text, re.I):
            return happened, todo
    return (text[:200] or "It stopped without saying why."), "Try again; if it fails the same way, open Activity."


def task_line(app: Dashboard, task: dict, tasks: list[dict]) -> str:
    """One background task in words: what it is, what it's on, and where it's got to."""
    from .worker import OWN_LANE

    about = app.tracker.get(task["job_id"]) if task["job_id"] else None
    name = TASK_NAMES.get(task["kind"], task["kind"])
    on = (f' · <a href="/job/{about["id"]}">{esc(about["title"][:50])}</a>' if about else "")
    if task["status"] == "waiting":
        where = '<a href="/">answer its question on Today</a>'
    elif task["status"] == "queued":
        ahead = sum(t["status"] in ("queued", "running") and t["id"] < task["id"] and t["kind"] not in OWN_LANE
                    for t in tasks)
        where = ("starts alongside other work" if task["kind"] in OWN_LANE else
                 f"waiting for {ahead} task(s) ahead" if ahead else "starting")
    elif task["kind"] in PREPARES and about:
        state = prepare_progress(app, about["id"]) or {}
        where = f'{state["current"]["name"].lower()}…' if state.get("current") else "starting…"
    else:
        where = esc((task["result"] or "running…")[:80])
    return f'<li><span class=spin></span><b>{esc(name)}</b>{on} <span class=muted>· {where}</span></li>'


def tray(app: Dashboard) -> str:
    """Background work on every page: what's running, what's waiting, and what failed lately."""
    from . import worker

    # Waiting and running tasks whatever their number, then the next few queued (the oldest run
    # first), and the rest of the queue as a count: the newest 40 by number were all far-off queued
    # prepares in a long run, which hid the ones running and the questions waiting for you.
    db = app.tracker.db
    rows = lambda sql: [dict(r) for r in db.execute(sql)]  # noqa: E731
    now_on = rows("SELECT * FROM tasks WHERE status IN ('waiting','running','stopping') ORDER BY id")
    upcoming = rows("SELECT * FROM tasks WHERE status = 'queued' ORDER BY id LIMIT 1")
    more = db.execute("SELECT COUNT(*) FROM tasks WHERE status = 'queued'").fetchone()[0] - len(upcoming)
    since = utc_days_ago(2 / 24)
    failed = [t for t in rows(f"SELECT * FROM tasks WHERE status = 'failed' AND updated_at >= '{since}' "
                              f"AND id > {int(app.tray_seen)} ORDER BY updated_at DESC LIMIT 3")]
    active = now_on + upcoming
    tasks = active + failed
    if not active and not failed:
        return '<div id=tray hidden></div>'
    items = [task_line(app, t, tasks) for t in active]
    if more > 0:
        items.append(f'<li class=muted>…and {more} more queued. <a href="/">Progress on Today</a></li>')
    for task in failed[:3]:
        about = app.tracker.get(task["job_id"]) if task["job_id"] else None
        happened, todo = plain_error(task["result"] or "")
        link = f' <a href="/job/{about["id"]}">Open the job</a>' if about else ""
        items.append(f'<li class=bad><b>{esc(TASK_NAMES.get(task["kind"], task["kind"]))} failed:</b> '
                     f'{esc(happened)} <span class=muted>{esc(todo)}</span>{link}</li>')
    stalled = any(t["status"] == "queued" for t in active) and not worker.running()
    if stalled:
        items.append('<li class=bad><b>Background work isn\'t running,</b> so queued tasks can\'t start. '
                     + form(app, "/start-worker", "Start it") + '</li>')
    clear = form(app, "/tray/clear", "Hide failures") if failed else ""
    head = (f'{len(now_on)} running or waiting, {len(upcoming) + max(0, more)} queued' if active else "Recent problems") + (
        f' · {len(failed)} failed' if failed and active else "")
    needs_you = any(t["status"] == "waiting" for t in now_on) or stalled
    return (f'<div id=tray{" data-active" if active else ""}><details{" open" if needs_you else ""}><summary><b>Background work</b> '
            f'<span class=muted>{head}</span></summary><ul>{"".join(items)}</ul>{clear}</details></div>')


def waiting_on_you(app: Dashboard) -> list[dict]:
    """Applications that need you: needs_you ones, and prepared ones with required answers blank."""
    out = []
    for job in app.tracker.with_status("needs_you", "prepared"):
        packet = packets.load(job) if job["status"] == "prepared" else None
        if job["status"] == "needs_you" or (packet and packets.missing(packet)):
            out.append(job)
    return out


# ----- getting started --------------------------------------------------------

# How long the waits take, from real runs: reading a resume PDF, reading every company's job
# list, and preparing one application.
TAKES = {"resume": "under 2 minutes", "refresh": "2 to 6 minutes", "prepare": "a minute or two"}
STARTED = ("prepared", "needs_you", "approved", "submitting", "submitted")  # An application exists.
SETUP_SKIPPED = "setup-skipped"  # Files in data/: you chose to skip Get started,
REVIEW_SEEN = "first-review-seen"  # and you've read the note on your first application.


# Get started, in order (the demo command prints them too).
SETUP_STEPS = (("connect", "Connect Claude"), ("resume", "Add your resume"), ("wants", "Say what you want"),
               ("first", "Get your first application"))


def setup_steps(app: Dashboard) -> list[dict]:
    """The steps to your first application, each done or not, worked out from what you've done."""
    try:
        prefs = config.load_profile().get("preferences") or {}
    except SystemExit:  # No profile yet.
        prefs = {}
    done = {"connect": not app.llm_missing, "resume": (config.PROFILE_DIR / "resume.md").exists(),
            "wants": bool(prefs.get("description") or prefs.get("roles")),
            "first": bool(app.tracker.with_status(*STARTED))}
    return [{"key": key, "title": title, "done": done[key]} for key, title in SETUP_STEPS]


def setup_open(app: Dashboard) -> bool:
    """Today shows Get started instead until your first application, unless you skipped it."""
    return not setup_steps(app)[-1]["done"] and not (config.DATA_DIR / SETUP_SKIPPED).exists()


def upload_form(app: Dashboard, back: str = "") -> str:
    """Resume PDFs, dropped anywhere on the box or chosen. Kept as you left it while the page updates."""
    fields = f'<input type=hidden name=next value="{esc(back)}">' if back else ""
    return (f'<form method=post action="/resumes/upload" enctype="multipart/form-data" id=upload data-keep>'
            f'<input type=hidden name=token value="{app.token}">{fields}'
            f'<label class=dropzone><input type=file name=pdf accept="application/pdf,.pdf" multiple>'
            f'<b>Drop your resume PDF here</b> <span class=muted>or click to choose. Several versions are fine: '
            f'they\'re merged into one.</span><span class=picked></span></label>'
            f'<div class=row style="margin-top:10px"><button class=primary>Upload and read</button></div></form>')


def resume_step(app: Dashboard, busy: set) -> str:
    if busy & {"import_resume", "merge_resumes"}:
        return (f'<p><span class=spin></span> Reading your resume. Usually {TAKES["resume"]}. '
                f'<b>Meanwhile, tell us what you want below.</b></p>')
    proposal = resumes.proposal()
    if not proposal:
        return (upload_form(app, "/setup") + '<p class=muted style="margin:10px 0 0">It\'s read with its wording '
                'kept and becomes your master resume: each application gets a tailored cut of it, never invented '
                'lines. No PDF? <a href="/resumes">Write it on Resumes</a> instead.</p>')
    lines = [line.strip() for line in proposal["markdown"].splitlines() if line.strip()]
    name = next((line[2:] for line in lines if line.startswith("# ")), "")
    contact = lines[lines.index("# " + name) + 1] if name and lines.index("# " + name) + 1 < len(lines) else ""
    contact = "" if contact.startswith("#") else contact
    sections = [line[3:] for line in lines if line.startswith("## ")]
    roles = sum(line.startswith("### ") for line in lines)
    checks = proposal["checks"]
    flagged = any(checks.get(k) for k in ("invented_numbers", "unknown_words", "left_out")) or proposal.get("possible")
    look = ('<div class="flash warn" style="margin:10px 0 0">A few lines need a look before you accept: '
            '<a href="/resumes">see them on Resumes</a>.</div>' if flagged else "")
    return (f'<p>Here\'s what was read. <b>Is this you?</b></p><div class=whoami><b>{esc(name or "No name found")}</b>'
            f'<div>{esc(contact)}</div><div class=muted>{len(sections)} sections ({esc(", ".join(sections[:6]))}), '
            f'{roles} roles or projects</div></div>{look}'
            f'<div class=row style="margin-top:12px">{form(app, "/resumes/accept", "Yes, use this", {"next": "/setup"}, True)}'
            f'<a class=button href="/resumes">Read all of it first</a></div>'
            f'<p class=muted style="margin:8px 0 0">Your name, contact details and school are read from it for the '
            f'forms; you can edit anything later on Resumes and Profile.</p>')


def wants_step(app: Dashboard) -> str:
    prefs = config.load_profile().get("preferences") or {}
    types = prefs.get("job_types") or ["internship", "full_time"]
    boxes = "".join(f'<label class=row style="gap:6px"><input type=checkbox name=job_types value="{t}"'
                    f'{" checked" if t in types else ""}> {label}</label>'
                    for t, label in (("internship", "Internships"), ("full_time", "Full-time")))
    places = [p for p in prefs.get("locations") or [] if p.lower() != "any"]
    auth = config.load_profile().get("work_authorization") or {}
    if "authorized_in_us" in auth:
        status = f'<p class=muted style="margin:12px 0 0">Work authorization: {esc(auth.get("rule") or "set")}.</p>'
    else:
        options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in actions.AUTHORIZATION.items())
        status = (f'<p style="margin:12px 0 4px"><b>Your work authorization</b> <span class=muted>(nearly every form '
                  f'asks; answered from this by fixed rules, never guessed)</span></p><select name=authorization '
                  f'style="width:auto"><option value="">Not listed: I\'ll set it on Profile</option>{options}</select>')
    return (f'<form method=post action="/setup/wants" id=wants data-keep><input type=hidden name=token value="{app.token}">'
            f'<p style="margin:0 0 4px"><b>What are you looking for?</b> <span class=muted>(in your own words: roles, '
            f'fields, kinds of teams; anything that makes a job right or wrong for you)</span></p>'
            f'<textarea name=description required style="min-height:100px" placeholder="e.g. Software or ML '
            f'engineering internships for summer 2027, ideally at product companies. Not interested in sales.">'
            f'{esc(prefs.get("description", ""))}</textarea>'
            f'<div class=row style="gap:18px;margin-top:10px">{boxes}</div>'
            f'<p style="margin:12px 0 4px"><b>Where?</b> <span class=muted>(one per line; "United States" for anywhere in the US; "Remote" for remote in the '
            f'US; empty for anywhere)</span></p><textarea name=locations style="min-height:60px" placeholder="New York, '
            f'NY&#10;Remote">{esc(chr(10).join(places))}</textarea>'
            f'<p style="margin:12px 0 4px"><b>Internship season</b> <span class=muted>(e.g. Summer 2027; empty for '
            f'any)</span></p><input type=text name=terms value="{esc(", ".join(prefs.get("terms") or []))}">'
            f'{status}<div class=row style="margin-top:14px"><button class=primary>Save and find jobs</button>'
            f'<span class=muted>Everything else has sensible defaults; fine-tune it later on '
            f'<a href="/search">Search</a>.</span></div></form>')


def first_step(app: Dashboard, busy: set, tasks: list[dict]) -> str:
    paste = (f'<h3>Have a job in mind?</h3><form method=post action="/link" class=row>'
             f'<input type=hidden name=token value="{app.token}"><input type=url name=url required '
             f'placeholder="Paste its link, e.g. https://jobs.lever.co/…" style="flex:1;min-width:240px">'
             f'<button class=primary>Prepare this job</button></form>')
    preparing = next((t for t in tasks if t["kind"] in PREPARES and t["status"] in ("queued", "running", "stopping")),
                     None)
    if preparing:
        job = app.tracker.get(preparing["job_id"]) or {}
        named = f'{esc(job.get("title", "the job"))} at {esc(job.get("company", ""))}'
        return (f'<p><span class=spin></span> Preparing <a href="/job/{preparing["job_id"]}">{named}</a>. Usually '
                f'{TAKES["prepare"]}: it reads the posting, checks your fit, tailors your resume, writes the cover '
                f'letter and answers, and fills in the form, stopping before submit. '
                f'<a href="/job/{preparing["job_id"]}">Watch each step on its page.</a></p>')
    # A pick that couldn't go ahead (set aside once its posting was read): say why, and offer the next.
    since = utc_days_ago(2 / 24)
    tried = [app.tracker.get(t["job_id"]) for t in tasks
             if t["kind"] in PREPARES and t["status"] == "done" and t["updated_at"] >= since]
    stopped = next((j for j in tried if j and j["status"] in NOT_PREPARED), None)
    note = (f'<div class="flash warn">Your pick, <a href="/job/{stopped["id"]}">{esc(stopped["title"])} at '
            f'{esc(stopped["company"])}</a>, was {say(stopped["status"]).lower()}: {esc(stopped["reason"] or "")} '
            f'That\'s found only once the whole posting is read. Pick another below.</div>' if stopped else "")
    found = app.tracker.with_status("found")
    ranked = [j for j in found if matching.ranking_score(j)[1] != "keyword"]
    if not ranked and busy & {"refresh", "score_matches"}:
        find = (f'<p><span class=spin></span> {"Ranking the jobs found against what you want" if "score_matches" in busy else "Reading the job lists for your search"}. '
                f'Your first matches usually show in under a minute. You can paste a link above meanwhile.</p>')
    elif found:
        picks, _ = actions.top_picks(app.tracker, app.settings, 5)
        rows = []
        for job in picks:
            score, kind = matching.ranking_score(job)
            badge = (f'<span class="score {"b-high" if score >= 80 else "b-mid" if score >= 60 else "b-low"}">{score}'
                     f'</span>' if score is not None and kind != "keyword" else '<span class=muted>—</span>')
            rows.append(f'<tr><td>{badge}</td><td><a href="/job/{job["id"]}">{esc(job["title"])}</a><div class=muted>'
                        f'{esc(job["company"])} · {esc((job["location"] or "")[:60])}</div></td>'
                        f'<td>{form(app, "/prepare", "Prepare this one", {"job_id": job["id"]})}</td></tr>')
        more = (f' <span class=spin></span> Still reading company job boards ({TAKES["refresh"]} in all): more '
                f'matches join as they\'re found.' if busy & {"refresh", "score_matches"} else "")
        find = (f'<p class=muted>Your best matches so far, one per company. Pick one to start: it takes '
                f'{TAKES["prepare"]}, and you can prepare more later from <a href="/jobs">Ranked jobs</a>.{more}</p>'
                f'<table><tr><th>Match</th><th>Job</th><th></th></tr>{"".join(rows)}</table>')
    elif app.tracker.all():
        find = ('<p>None of the jobs read passed your search. Widen the places or season above (or on '
                '<a href="/search">Search</a>), then look again.</p>'
                + form(app, "/setup/find", "Look again"))
    else:
        find = (f'<p class=muted>Reads the job lists of thousands of companies ({TAKES["refresh"]}), then ranks them '
                f'against what you want.</p>' + form(app, "/setup/find", "Find my matches", primary=True))
    return f'{paste}<h3 style="margin-top:18px">Or let Job Agent find matches</h3>{note}{find}'


def page_setup(app: Dashboard, flash: str) -> bytes:
    """Get started: the steps to a first application, each done right here, one opening the next."""
    steps = setup_steps(app)
    tasks = app.tracker.tasks(30)
    busy = {t["kind"] for t in tasks if t["status"] in ("queued", "running", "stopping")}
    cards, blocked = [], False
    for n, step in enumerate(steps, 1):
        key = step["key"]
        if key == "first" and not all(s["done"] for s in steps[:-1]):
            blocked = True  # Preparing needs your resume and what you want.
        if step["done"]:
            summary = {"connect": esc(app.connection), "resume": 'Saved. <a href="/resumes">Edit it</a>',
                       "wants": 'Saved. <a href="/search">Fine-tune your search</a>',
                       "first": "Done."}[key]
            cards.append(f'<div class="card step done"><h2><span class=num>✓</span>{step["title"]} '
                         f'<span class=muted>· {summary}</span></h2></div>')
            continue
        if blocked:
            cards.append(f'<div class="card step locked"><h2><span class=num>{n}</span>{step["title"]}</h2></div>')
            continue
        body = {"connect": lambda: connect_state(app, "/setup"), "resume": lambda: resume_step(app, busy),
                "wants": lambda: wants_step(app), "first": lambda: first_step(app, busy, tasks)}[key]()
        cards.append(f'<div class="card step open" id=step-{key}><h2><span class=num>{n}</span>{step["title"]}</h2>'
                     f'{body}</div>')
        # A resume being read, or waiting for your yes, needn't hold up the next step.
        blocked = not (key == "resume" and (busy & {"import_resume", "merge_resumes"} or resumes.proposal()))
    done = sum(s["done"] for s in steps)
    skip = ("" if (config.DATA_DIR / SETUP_SKIPPED).exists() else
            form(app, "/setup/skip", "Skip, show me everything"))
    body = (f'<div class=row style="justify-content:space-between"><h1>Get started</h1>{quiet(skip)}</div>'
            f'<p class=muted style="margin-top:-6px">{done} of {len(steps)} done. Four steps to your first '
            f'application, about 5 minutes. Nothing is ever sent without you.</p>'
            f'<div class=progress><span style="width:{done * 100 // len(steps)}%"></span></div>{"".join(cards)}')
    return layout(app, "/setup", body, flash, refresh=bool(busy), title="Get started")


def first_review_note(app: Dashboard, job: dict) -> str:
    """On your first application, once: what to check before approving, and what approving does."""
    if (job["status"] not in ("prepared", "needs_you") or (config.DATA_DIR / REVIEW_SEEN).exists()
            or app.tracker.with_status("approved", "submitting", "submitted")):
        return ""
    return (f'<div class="card first-review"><h2>Your first application is ready. Here\'s what to check</h2><ol>'
            f'<li><b>The Application tab</b>: first the questions only you can answer (Job Agent never guesses a '
            f'fact about you), then the answers the model wrote in your name. Read those; the rest came from '
            f'what you\'ve already told it.</li>'
            f'<li><b>The tailored resume</b>, and the cover letter when the form has a place for one (the PDF '
            f'buttons): every line comes from your master resume, but read them as the hiring manager would.</li>'
            f'<li><b>The Review tab</b>: how to apply, and a hiring manager\'s quick first read.</li></ol>'
            f'<p style="margin:0">Happy with it? <b>Approve</b> it. Approving doesn\'t send anything: you submit '
            f'applications you submit from <a href="/queue">To review</a>, and you can watch the form being '
            f'filled in Chrome.</p><div class=row style="margin-top:10px">'
            f'{form(app, "/setup/review-seen", "Got it", {"job_id": job["id"]})}</div></div>')


def held_card(app: Dashboard, held: dict) -> str:
    """A run you paused: what's waiting, and one button to carry on."""
    total = sum(held.values())
    if not total:
        return ""
    what = " and ".join(f"{n} {TASK_NAMES.get(k, k).lower()}" for k, n in sorted(held.items(), key=lambda kv: -kv[1]))
    return (f'<div class="card run held"><div class=row style="justify-content:space-between"><div><h2 style="margin:0">'
            f'Run paused</h2><p class=muted style="margin:4px 0 0">{esc(what)} task(s) are on hold. Nothing new is '
            f'prepared until you resume.</p></div><div class=row>'
            + form(app, "/resume-held", f"Resume {total}", primary=True)
            + quiet(form(app, "/drop-held", "Discard them"))
              .replace("<button", '<button title="Take them off hold for good; the jobs stay under New, to prepare one by one"', 1)
            + '</div></div></div>')


def run_card(app: Dashboard, queued: dict) -> str:
    """A long run at a glance: what's left, what came of the last day's prepares, and roughly when
    it'll be through (from how long recent prepares took). Nothing when the queue is empty."""
    left = queued.get("prepare", 0) + queued.get("link", 0)
    if not left:
        return ""
    db = app.tracker.db
    day = db.execute("SELECT j.status, COUNT(*) FROM tasks t JOIN jobs j ON j.id = t.job_id WHERE t.kind = 'prepare' "
                     "AND t.status IN ('done','failed') AND t.updated_at >= datetime('now','-1 day') GROUP BY j.status").fetchall()
    outcome = dict(day)
    done = sum(outcome.values())
    running = db.execute("SELECT COUNT(*) FROM tasks WHERE kind = 'prepare' AND status = 'running'").fetchone()[0]
    paused = db.execute("SELECT result FROM tasks WHERE status = 'queued' AND result LIKE 'Waiting:%' LIMIT 1").fetchone()
    pace = db.execute("SELECT COUNT(*) FROM tasks WHERE kind = 'prepare' AND status IN ('done','failed') "
                      "AND updated_at >= datetime('now','-2 hours')").fetchone()[0] / 2
    hours = left / pace if pace >= 1 else None
    eta = ("working out the pace" if hours is None else "under an hour left" if hours < 1 else
           f"about {hours:.0f} hour{'s' if round(hours) != 1 else ''} left at {pace:.0f} an hour")
    ready = outcome.get("prepared", 0) + outcome.get("approved", 0) + outcome.get("needs_you", 0)
    parts = [f"<b>{ready}</b> ready to review", f"<b>{outcome.get('filtered_out', 0)}</b> set aside (low fit or filters)",
             f"<b>{outcome.get('failed', 0) + outcome.get('closed', 0)}</b> failed or closed"]
    total = left + done
    bar = round(100 * done / total) if total else 0
    return (f'<div class="card run"><div class=row style="justify-content:space-between"><h2 style="margin:0">Preparing '
            f'applications</h2><span class=muted>{running} running · {left} queued · {eta}</span></div>'
            f'<div class=progress><span style="width:{bar}%"></span></div>'
            f'<p class=muted style="margin:6px 0 0">Last 24 hours: {" · ".join(parts)}. '
            f'<a href="/queue">Review what\'s ready</a>.</p>'
            + (f'<p class="warn" style="margin:6px 0 0">{esc(paused[0])}</p>' if paused else "") + "</div>")


def page_today(app: Dashboard, flash: str) -> bytes:
    jobs = app.tracker.all()
    counts = {s: 0 for s in ORDER}
    for job in jobs:
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    counts["needs_you"] = len(waiting_on_you(app))  # Incl. prepared packets with blank required answers.
    stats = "".join(f'<a class="stat st-{s}" href="{"/queue" if s == "needs_you" else f"/jobs?status={s}"}" '
                    'style="text-decoration:none;color:inherit">'
                    f'<b>{counts[s]}</b><span class="muted">{say(s)}</span></a>'
                    for s in ("found", "prepared", "needs_you", "approved", "submitted", "filtered_out")
                    if s in counts)
    # What the Tasks card shows: every question waiting for you, what's running now, then the latest
    # finished. Not the newest by number: with a long queue those are all far-off queued ones, and
    # a CAPTCHA question asked by an older task never appeared here.
    db = app.tracker.db
    pick = lambda where, limit: [dict(r) for r in db.execute(  # noqa: E731
        f"SELECT * FROM tasks WHERE {where} ORDER BY updated_at DESC LIMIT {limit}")]
    tasks = (pick("status = 'waiting'", 20) + pick("status IN ('running','stopping')", 12)
             + pick(f"status IN ('done','failed','stopped') AND COALESCE(result, '') NOT LIKE '{HELD}%'", 10))
    held = dict(db.execute(f"SELECT kind, COUNT(*) FROM tasks WHERE status = 'stopped' AND result LIKE '{HELD}%' "
                           "GROUP BY kind").fetchall())
    queued = dict(db.execute("SELECT kind, COUNT(*) FROM tasks WHERE status = 'queued' GROUP BY kind").fetchall())
    # Reload while the worker is busy, but not while it waits for you to type.
    waiting = any(t["status"] == "waiting" for t in tasks)
    running = not waiting and (bool(queued) or any(t["status"] in ("running", "stopping") for t in tasks))
    rows, explained = [], set()
    for task in tasks:
        reply = ""
        if task["status"] == "waiting":
            reply = '<div class=muted style="font-size:12px">Answer it above.</div>' 
        if task["status"] == "queued" or (task["status"] == "running" and task["kind"] in stopping.STOPPABLE):
            reply += form(app, "/stop-task", "Stop" if task["status"] == "running" else "Cancel", {"task_id": task["id"]})
        about = app.tracker.get(task["job_id"]) if task["job_id"] else None
        job = (f'<br><a href="/job/{about["id"]}">{esc(about["title"])} at {esc(about["company"])}</a>'
               if about else "")
        result = (task["result"] or "")[:160]
        if task["status"] in ("running", "waiting", "stopping") and task["kind"] in PREPARES:
            # An older run's result isn't this one's: say where this one has got to.
            state = prepare_progress(app, about["id"]) if about else None
            result = f'{state["current"]["name"]}…' if state and state.get("current") else ""
        if task["status"] == "failed":
            result = " ".join(plain_error(task["result"] or ""))
        if task["kind"] == "prepare" and re.fullmatch(r"[a-z_]+", result):  # A status: say why,
            latest = about and about["id"] not in explained  # with the job's reason for its newest run only.
            result = say(result) + (f": {about['reason']}" if latest and about["reason"] else "")
            explained.add(task["job_id"])
        # A prepare that ran to its end is "done" whatever came of it: show what came of it.
        shown = task["status"]
        if shown == "done" and task["kind"] in PREPARES:
            text = task["result"] or ""
            shown = ("failed" if text.startswith("Failed") else "needs_you" if text.startswith("Needs you") else
                     "filtered_out" if text.startswith("Not prepared") else "prepared" if text.startswith("Prepared") else shown)
        rows.append(f'<tr><td>{task["id"]}</td><td>{esc(TASK_NAMES.get(task["kind"], task["kind"]))}{job}</td>'
                    f'<td>{pill(shown)}{reply}</td>'
                    f'<td class="muted">{esc(result[:220])}</td></tr>')
    asking = "".join(f'<div class="flash warn"><b>Waiting for you:</b> {esc(t["question"])}'
                     + (f' <a href="/job/{t["job_id"]}">(the job)</a>' if t["job_id"] else "")
                     + form(app, "/reply", "Send", {"task_id": t["id"]}, True,
                            '<input type=text name=answer placeholder="done" style="max-width:220px;margin:8px 8px 0 0">')
                     + '<div class=muted style="margin-top:6px">A CAPTCHA or sign-in is in Job Agent\'s own Chrome window '
                     '(a second Chrome in your Dock or Cmd+Tab). If no one answers in 5 minutes, the job waits as "needs '
                     'you" and the others continue.</div></div>'
                     for t in tasks if t["status"] == "waiting")
    body = f"""
    <h1>Today</h1>
    {asking}
    {run_card(app, queued)}
    {held_card(app, held)}
    {link_card(app)}
    <div class="stats">{stats}</div>
    <div class="card" style="margin-top:16px"><div class="row">
      {form(app, "/refresh", "Refresh job lists", primary=True)}
      {form(app, "/discover", "Discover companies")}
      {form(app, "/salaries", "Look up salaries")}
      {form(app, "/prepare-top", "Prepare top matches", extra='<input type=number name=count value=3 min=1 max=20 style="width:70px;margin-right:6px">')}
      <span class="muted">Submitted today: {app.tracker.submitted_today()} of {app.settings.daily_submit_limit}
      · {esc(app.connection)}</span>
    </div></div>
    {top_matches_card(app)}
    {outreach_card(app)}
    <div class="card"><h2>Ask the assistant</h2>
    <form method=get action="/assistant"><textarea name=q rows=2 required
    placeholder="Find my 5 best matches in NYC or remote, one per company, and prepare them."></textarea>
    <div class=row style="margin-top:8px"><button class=primary>Open in the assistant</button>
    <span class=muted>It can find, prepare and fix applications, edit your resume and profile, and search the web.
    Nothing is submitted until you confirm.</span></div></form></div>
    {results_card(app)}
    <details class="card tasks"{" open" if running else ""}><summary><b>Task log</b> <span class=muted style="font-weight:400;font-size:13px">the
    background tasks themselves, running now and latest finished · <a href="/activity">all activity</a></span></summary><table><tr><th>#</th><th>Task</th><th>Status</th><th>Result</th></tr>
    {"".join(rows) or '<tr><td colspan=4 class=muted>Nothing yet. Refresh the job lists to start.</td></tr>'}
    </table></details>"""
    return layout(app, "/", body, flash, refresh=running)


def link_card(app: Dashboard) -> str:
    """Paste a job's link: the whole application is made for that one job."""
    return (f'<div class="card link-card"><h2>Apply to a job you found</h2>'
            f'<form method=post action="/link" class=row><input type=hidden name=token value="{app.token}">'
            f'<input type=url name=url required placeholder="Paste a job posting link, e.g. https://jobs.lever.co/…" '
            f'style="flex:1;min-width:240px"><button class=primary>Prepare this job</button></form>'
            f'<p class=muted style="margin:8px 0 0">Job Agent reads the posting and checks how well you fit. If the fit '
            f'is low it stops and asks you. Otherwise it tailors your resume, writes the cover letter and answers, '
            f'fills in the application and stops before submitting, for you to review. Usually a few minutes; '
            f'you can keep using the app meanwhile.</p></div>')


def top_matches_card(app: Dashboard) -> str:
    """When the latest "Prepare top matches" prepared nothing because every job scored under
    your fit threshold: the closest ones, to prepare anyway."""
    from .worker import TOP_PICK

    since = utc_days_ago(RECENT_HOURS / 24)
    batch = [t for t in app.tracker.tasks(60) if t["kind"] == "prepare" and (t["arg"] or "").startswith(TOP_PICK)
             and t["updated_at"] >= since]
    if not batch or any(t["status"] in ("queued", "running", "stopping") for t in batch):
        return ""
    jobs = {t["job_id"]: app.tracker.get(t["job_id"]) for t in batch}
    jobs = [j for j in jobs.values() if j]
    if any(j["status"] in ("prepared", "needs_you", "approved", "submitting", "submitted") for j in jobs):
        return ""
    low = sorted((j for j in jobs if actions.below_threshold(j)), key=lambda j: -(j["fit_score"] or 0))
    if not low:
        return ""
    threshold = config.fit_threshold(config.load_profile(), app.settings)
    rows = "".join(f'<tr><td><input type=checkbox name=ids value="{j["id"]}" checked></td>'
                   f'<td><a href="/job/{j["id"]}">{esc(j["title"])}</a><div class=muted>{esc(j["company"])}</div></td>'
                   f'<td><b>{j["fit_score"]}</b></td></tr>' for j in low)
    return (f'<div class=card><h2>None of your top matches passed your fit threshold</h2>'
            f'<p class=muted>Prepare top matches checked {len(jobs)} job(s); each scored under {threshold} after '
            f'reading the whole posting. Open one to see why, or prepare the closest anyway: it reuses the fit '
            f'check and writes the rest of the application, which you still review before anything is sent.</p>'
            f'<form method=post action="/prepare-anyway-many"><input type=hidden name=token value="{app.token}">'
            f'<table><tr><th></th><th>Job</th><th>Fit</th></tr>{rows}</table>'
            f'<div class=row style="margin-top:10px"><button class=primary>Prepare these anyway</button>'
            f'<a class=button href="/search">Change your threshold</a></div></form></div>')


def outreach_card(app: Dashboard) -> str:
    """Who to follow up with, or try next, from the people you emailed."""
    rows = []
    for due in people.due(app.tracker):
        job, person = due["job"], due["person"]
        where = f'<a href="/job/{job["id"]}#people">{esc(job["title"])}</a> at {esc(job["company"])}'
        if due["action"] == "follow_up":
            what = (f'Follow up with <b>{esc(person["name"])}</b>: emailed {due["days"]} days ago, no reply yet.')
            buttons = send_buttons(app, job["id"], person["id"], follow_up=True)
        else:
            what = (f'No reply in {due["days"]} days: try <b>{esc(person["name"])}</b> '
                    f'<span class=muted>({esc(people.KINDS[person["kind"]].lower())})</span>.')
            buttons = send_buttons(app, job["id"], person["id"])
        rows.append(f'<tr><td>{what}<div class=src>{where}</div></td><td><div class=row>{" ".join(buttons)}'
                    f'</div></td></tr>')
    if not rows:
        return ""
    return (f'<div class=card><h2>People to follow up with</h2><table>{"".join(rows)}</table>'
            f'<p class=muted>Sent today: {app.tracker.contacted_today()} of {people.daily_limit()}. Mark replies on '
            f'each job\'s page to stop the reminders.</p></div><script src="/people.js"></script>')


HELD = "Held: you paused the run"


def school_dates_card(app: Dashboard, waiting: list) -> str:
    """The questions most applications wait on are your school dates (forms ask month and year;
    resumes give a year, or a term): set once here, filled into every application asking."""
    from .answers import EDUCATION_ROW, MONTHS, month_year

    blanks = sum(1 for _, packet in waiting for a in packets.missing(packet or {"answers": []})
                 if EDUCATION_ROW.match(a["key"]))
    degrees = config.load_profile().get("education") or []
    if not blanks or not degrees:
        return ""

    def pick(name, chosen):
        return (f'<select name={name}><option value="">Month</option>'
                + "".join(f'<option{" selected" if m == chosen else ""}>{m}</option>' for m in MONTHS) + "</select>")

    rows = []
    for i, degree in enumerate(degrees):
        (sm, sy), (em, ey) = month_year(degree.get("start")), month_year(degree.get("graduation"))
        rows.append(f'<tr><td><b>{esc(degree.get("degree") or "")}</b> <span class=muted>{esc(degree.get("school") or "")}</span></td>'
                    f'<td><div class=dates>{pick(f"sm{i}", sm)}<input name=sy{i} value="{esc(sy or "")}" placeholder="Year" '
                    f'inputmode=numeric maxlength=4></div></td><td><div class=dates>{pick(f"em{i}", em)}<input name=ey{i} '
                    f'value="{esc(ey or "")}" placeholder="Year" inputmode=numeric maxlength=4></div></td></tr>')
    return (f'<div class="card answer-once"><h2>Your school dates <span class=muted style="font-weight:400">'
            f'· {blanks} blank answer(s) across your applications</span></h2>'
            '<p class=muted style="margin-top:0">Application forms ask for the month and year. Set them once: they '
            'go into your profile and every application waiting on them.</p>'
            f'<form method=post action="/school-dates"><input type=hidden name=token value="{app.token}">'
            '<input type=hidden name=back value="/queue?show=answer">'
            '<table class=compact><tr><th>Degree</th><th>Started</th><th>Finished (or expected)</th></tr>'
            + "".join(rows) + '</table><div class=row style="margin-top:10px"><button class=primary>Save and fill '
            'applications</button></div></form></div>')


def shared_questions_card(waiting: list) -> str:
    """Other questions several applications wait on: answered once on one job with "remember for
    other applications", the rest pick it up."""
    from collections import Counter

    from .answers import EDUCATION_ROW

    count, first = Counter(), {}
    for job, packet in waiting:
        for answer in packets.missing(packet or {"answers": []}):
            if EDUCATION_ROW.match(answer["key"]):
                continue
            label = answer["label"].strip()
            count[label] += 1
            first.setdefault(label, job["id"])
    shared = [(label, n) for label, n in count.most_common(8) if n > 1]
    if not shared:
        return ""
    items = "".join(f'<li><a href="/job/{first[label]}#t-application">{esc(label[:140])}</a> '
                    f'<span class=muted>· {n} applications</span></li>' for label, n in shared)
    return ('<div class="card answer-once"><h2>Asked in several applications</h2><p class=muted style="margin-top:0">'
            'Answer it on one job and tick “remember for other applications”, then press <b>Fill from profile</b> '
            f'below.</p><ul class=plain>{items}</ul></div>')


QUEUE_VIEWS = {"ready": "Ready to submit", "answer": "Needs your answers", "yourself": "Apply yourself",
               "approved": "Submitting", "all": "All"}


def page_queue(app: Dashboard, flash: str, show: str = "") -> bytes:
    """Prepared applications, built to review many: a tab per state, the scores that matter in
    columns (fit, ATS keyword match, how to apply), and one box to select every ready one."""
    from . import systems

    advisor = strategy.Advisor(app.tracker, app.settings)
    jobs = app.tracker.with_status(*QUEUE, order="fit_score DESC, id")
    groups: dict[str, list] = {"ready": [], "answer": [], "yourself": [], "approved": []}
    for job in jobs:
        packet = packets.load(job)
        blank = job["status"] == "needs_you" or (job["status"] == "prepared" and packet and packets.missing(packet))
        key = ("yourself" if packet and packet.get("apply_yourself") else "answer" if blank else
               "approved" if job["status"] in ("approved", "submitting") else "ready")
        groups[key].append((job, packet))
    order = ("ready", "answer", "yourself", "approved")
    if show not in QUEUE_VIEWS:  # Opened plainly: the first tab with something in it.
        show = next((k for k in order if groups[k]), "ready")
    shown = [item for key in (order if show == "all" else (show,)) for item in groups[key]]
    rows = []
    for job, packet in shown:
        advice = advisor.advise(job, packet)
        route = (f'<span class="pill {advice["route"]}" title="{esc(advice["headline"])}">{advice["label"]}</span>'
                 if advice else "")
        ats = (packet or {}).get("ats")
        if ats:
            # The tailored page's match. (Your multi-page master holds more words, so comparing the
            # one-page resume against it showed a "drop" on nearly every row: noise, not news.)
            score = ats["after"]["score"]
            ats_cell = f'<b class="{"good" if score >= 70 else "warn" if score >= 50 else "bad"}">{score}</b>'
        else:
            ats_cell = '<span class=muted>–</span>'
        auto = job["ats"] in systems.SUPPORTED
        where = (f'<span class="tag {"auto" if auto else ""}" title="{"Job Agent submits it after you approve" if auto else "You submit it yourself, with the prepared resume and answers"}">'
                 f'{esc(job["ats"] or "site")}{" · auto" if auto else ""}</span>')
        missing = len(packets.missing(packet)) if packet else 0
        box = ""
        state = (f'<a class="button small" href="/job/{job["id"]}/apply">Apply yourself →</a>' if packet and packet.get("apply_yourself") else
                 f'<a href="/job/{job["id"]}" class=warn>Answer {missing} →</a>' if missing else
                 f'<a href="/job/{job["id"]}" class=muted>Submitting…</a>' if job["status"] in ("approved", "submitting") else
                 pill(job["status"]) if job["status"] != "prepared" else
                 f'<a class="button primary small" href="/job/{job["id"]}">Review &amp; submit →</a>')
        if job["status"] == "needs_you" and job["reason"]:
            # One line of why; all of it on hover. The common ones in a word.
            reason = job["reason"]
            short = ("CAPTCHA to solve" if re.search(r"captcha|human.?(check|verification)|slide right", reason, re.I) else
                     "Needs an account" if re.search(r"needs an account|create one", reason, re.I) else
                     "Verification code" if re.search(r"verification code", reason, re.I) else
                     "Browser closed mid-way" if re.search(r"TargetClosed|browser has been closed", reason) else
                     reason.removeprefix("It asked you: ")[:70] + ("…" if len(reason) > 70 else ""))
            state += f'<div class=muted style="font-size:12px" title="{esc(reason)}">{esc(short)}</div>'
            if not packet:
                state += '<div style="margin-top:4px">' + prepare_button(app, job) + "</div>"
        band = "b-high" if (job["fit_score"] or 0) >= 80 else "b-mid" if (job["fit_score"] or 0) >= 60 else "b-low"
        rows.append(f'<tr><td>{box}</td><td><a href="/job/{job["id"]}"><b>{esc(job["title"])}</b></a>'
                    f'<div class=muted>{esc(job["company"])} · {esc((job["location"] or "")[:50])} {pay_tag(job)}{where}</div></td>'
                    f'<td><span class="score {band}">{esc(job["fit_score"] if job["fit_score"] is not None else "–")}</span></td>'
                    f'<td>{ats_cell}</td><td>{route}</td><td>{state}</td></tr>')
    tabs = "".join(f'<a class="tab{" on" if key == show else ""}" href="/queue?show={key}">{label}'
                   f' <span class=muted>{len(groups[key]) if key != "all" else len(jobs)}</span></a>'
                   for key, label in QUEUE_VIEWS.items())
    approved = groups["approved"]
    send = ""  # Each approved application is submitted from its own final check, after you've seen it.
    left = max(0, app.settings.daily_submit_limit - app.tracker.submitted_today()) if hasattr(app.tracker, "submitted_today") else None
    empty = {"ready": "Nothing ready right now. Applications appear here as they're prepared.",
             "answer": "No application is waiting on an answer from you.",
             "yourself": "Nothing to apply to by hand. A site with a CAPTCHA lands here, with everything ready to copy.",
             "approved": "Nothing is being submitted."}
    selectable = any("class=pick" in r for r in rows)
    helpers = (school_dates_card(app, groups["answer"]) + shared_questions_card(groups["answer"])
               if show in ("answer", "all") and groups["answer"] else "")
    refill = (form(app, "/fill-from-profile", "Fill from profile", {"back": f"/queue?show={show}"})
              .replace("<button", '<button title="Fill blank answers your profile and saved answers can now give"', 1)
              if groups["answer"] else "")
    body = f"""<div class=pagehead><h1>To review</h1><p class=muted>Open one, read the resume, letter and answers,
    then press Submit (or ask for changes). Nothing is sent until you do.
    {f"{left} more can be submitted today." if left is not None else ""}</p></div>
    <div class="tabs filters">{tabs}<span class=spacer></span>{refill}</div>
    {helpers}
    <form method=post action="/approve"><input type=hidden name=token value="{app.token}">
    <div class="card flush"><table class=queue><tr><th>{'<input type=checkbox aria-label="Select all" onclick="for(const b of document.querySelectorAll(\'.pick\'))b.checked=this.checked">' if selectable else ''}</th>
    <th>Job</th><th title="How well you fit the posting, requirement by requirement">Fit</th>
    <th title="ATS keyword match of the tailored resume">ATS</th><th>How to apply</th><th></th></tr>
    {"".join(rows) or f'<tr><td colspan=6 class=muted style="padding:24px">{empty.get(show, empty["ready"])}</td></tr>'}
    </table></div>
    </form><div class="row">{send}</div>"""
    return layout(app, "/queue", body, flash)


ACTIVE = ("found", "prepared", "needs_you", "approved")


PER_PAGE = 50


def page_jobs(app: Dashboard, status: str, flash: str, query: str = "", page: int = 1) -> bytes:
    """Jobs ranked by score: the fit score once prepared, else the quick match score.
    `query` narrows by title, company or location; 50 roles a page."""
    profile = config.load_profile()
    threshold = config.fit_threshold(profile, app.settings)
    counts = app.tracker.status_counts()
    # Tabs only for statuses that have jobs, each with its count.
    views = [("active", "To apply", sum(counts.get(s, 0) for s in ACTIVE)),
             *[(s, say(s), counts[s]) for s in ORDER if counts.get(s)],
             ("all", "All", sum(counts.values()))]
    keep = f"&q={quote(query)}" if query else ""
    tabs = "".join(f'<a class="tab{" on" if key == status else ""}" href="/jobs?status={key}{keep}">{name} '
                   f'<span class=muted>{n}</span></a>' for key, name, n in views)
    wanted = ACTIVE if status == "active" else tuple(ORDER) if status == "all" else (status,)
    jobs = app.tracker.with_status(*wanted)
    words = query.lower().split()
    if words:
        jobs = [j for j in jobs if all(w in f"{j['title']} {j['company']} {j['location']}".lower() for w in words)]

    roles = matching.grouped(jobs)
    pages = max(1, -(-len(roles) // PER_PAGE))
    page = max(1, min(page, pages))
    unscored = len(matching.stale(app.tracker, profile, config.read_optional("resume.md") or "")) \
        if (profile.get("preferences", {}).get("description") or profile.get("preferences", {}).get("roles")) else None
    rows = []
    advisor = strategy.Advisor(app.tracker, app.settings)
    for job, others in roles[(page - 1) * PER_PAGE:page * PER_PAGE]:
        score, kind = matching.ranking_score(job)
        advice = advisor.advise(job, packets.load(job) if job["status"] in ("prepared", "approved", "needs_you") else None)
        route = (f'<div class=src><span class="pill {advice["route"]}" title="{esc(advice["headline"])}">'
                 f'{advice["label"]}</span> {esc(advice["headline"][:110])}</div>'
                 if advice and advice["route"] != "apply" else "")
        why = json.loads(job["details"] or "{}").get("match", {}).get("why", "") if kind == "match" else ""
        if job["status"] == "found":
            act = ('<div class=acts>' + prepare_button(app, job)
                   + quiet(form(app, "/skip", "Skip", {"job_id": job["id"], "back": f"/jobs?status={status}{keep}&page={page}"}))
                   .replace("<button", '<button title="Not interested: set it aside (undo on the Not interested tab)"', 1)
                   + '</div>')
        elif job["status"] in ("failed", "rejected", "skipped", "closed", "filtered_out"):
            act = form(app, "/requeue", "Move back to New", {"job_id": job["id"]})
        else:
            act = f'<a href="/job/{job["id"]}">open</a>'
        below = score is not None and kind != "keyword" and score < threshold
        band = ("" if score is None or kind == "keyword" else
                "b-high" if score >= 80 else "b-mid" if score >= threshold else "b-low")
        badge = (f'<span class="score {band}">{score}</span><span class=kind>{kind}</span>' if score is not None
                 else '<span class=muted>—</span>')
        rows.append(f'<tr class="{"below" if below else ""}"><td>{badge}</td>'
                    f'<td><a href="/job/{job["id"]}">{esc(job["title"])}</a>'
                    f'<div class=muted>{esc(job["company"])} · {esc((job["location"] or "")[:70])} · '
                    f'{pay_tag(job)}<a href="{esc(job["url"])}" target=_blank rel=noopener>posting ↗</a></div>'
                    f'{f"<div class=src>{esc(why)}</div>" if why else ""}{route}{also_listed(others)}</td>'
                    f'<td class=muted style="white-space:nowrap">{esc((job["posted_at"] or "")[:10])}'
                    f'<div class=src>{esc(job["ats"] or "")}</div></td>'
                    f'<td>{pill(job["status"])}'
                    f'<div class=muted>{esc((job["reason"] or "")[:120])}</div></td><td><div class=row>{act}</div></td></tr>')
    pager = ""
    if pages > 1:
        link = lambda n, text: f'<a class=button href="/jobs?status={status}{keep}&page={n}">{text}</a>'  # noqa: E731
        pager = (f'<div class=row style="margin-top:12px">{link(page - 1, "Previous") if page > 1 else ""}'
                 f'<span class=muted>Page {page} of {pages} · {len(roles)} roles</span>'
                 f'{link(page + 1, "Next") if page < pages else ""}</div>')
    if unscored is None:
        scoring = '<a href="/search">Describe what you\'re looking for</a> to rank jobs.'
    elif unscored:
        batch = min(unscored, matching.SHORTLIST)
        calls = -(-batch // matching.BATCH)
        scoring = (form(app, "/score", f"Rank the top {batch} with the model", primary=True)
                   + f' <span class=muted>{calls} model request(s), the best keyword matches first; '
                   f'{unscored} not yet ranked by the model</span>')
    else:
        scoring = '<span class=muted>Every job is ranked against your current description.</span>'
    recent, preparing = recent_prepares(app)
    refreshing = next((t for t in app.tracker.tasks(10) if t["kind"] == "refresh"
                       and t["status"] in ("queued", "running")), None)
    live = (f'<div class=flash><span class=spin></span> Refreshing the job lists: '
            f'{esc(refreshing["result"] or "starting")}. This list fills in as each batch lands.</div>'
            if refreshing else "")
    body = f"""<h1>Ranked jobs</h1>{live}{recent}
    <div class=card><div class=row>{scoring}</div>
    <p class=muted style="margin:10px 0 0">Score = <b>fit</b> (read the whole posting, when prepared),
    <b>match</b> (the model on title, company and location against your description) or
    <b>keyword</b> (free and instant: title words against your role titles and description; ranked below
    model scores). Greyed rows are below your
    threshold of <b>{threshold}</b> (<a href="/search">change</a>); jobs whose fit falls below it aren't prepared.</p></div>
    <div class="tabs">{tabs}</div>
    <form method=get action="/jobs" class=row style="margin:0 0 14px"><input type=hidden name=status value="{esc(status)}">
    <input type=text name=q value="{esc(query)}" placeholder="Search title, company or location" style="max-width:420px">
    <button>Search</button>{'<a href="/jobs?status=' + esc(status) + '">Clear</a>' if query else ''}</form>
    <div class="card"><table><tr><th>Score</th><th>Job</th><th>Posted</th><th>Status</th><th></th></tr>
    {"".join(rows) or '<tr><td colspan=5 class=muted>' + ('No jobs match “' + esc(query) + '”.' if query else
     'None with this status.' if counts else
     f'No jobs yet. Job Agent reads the job lists of thousands of companies ({TAKES["refresh"]}), keeps the ones '
     f'that fit your <a href="/search">search</a>, and ranks them here, best first. '
     + form(app, "/refresh", "Refresh job lists", primary=True)) + '</td></tr>'}</table>
    {pager}</div>"""
    return layout(app, "/jobs", body, flash, refresh=bool(refreshing) or preparing)


RECENT_HOURS = 12


def recent_prepares(app: Dashboard) -> tuple[str, bool]:
    """Jobs you asked to prepare in the last few hours and what became of each (a job set aside
    leaves this list's To apply tab, so it's said here), and whether any is still running."""
    since = utc_days_ago(RECENT_HOURS / 24)
    seen, rows, running = set(), [], False
    for task in app.tracker.tasks(40):
        if task["kind"] not in PREPARES or task["job_id"] in seen or task["updated_at"] < since:
            continue
        seen.add(task["job_id"])
        job = app.tracker.get(task["job_id"])
        if job is None or (task["status"] == "stopped" and job["status"] == "found"):
            continue  # Cancelled or stopped by you: nothing became of it to report.
        busy = task["status"] in ("queued", "running")
        running |= busy
        if busy:
            state = prepare_progress(app, job["id"]) or {}
            now = ("queued" if "waiting" in state else
                   f'{state["current"]["name"]}…' if state.get("current") else "starting…")
            outcome = (f'{pill("preparing")} <span class=muted>{esc(now)} '
                       f'({len(state.get("done", []))} step(s) done)</span>')
        else:
            outcome = (f'{pill(job["status"])} '
                       f'<span class=muted>{esc((job["reason"] or "")[:140])}</span>')
            if actions.below_threshold(job):
                outcome += " " + form(app, "/prepare-anyway", "Prepare anyway", {"job_id": job["id"]})
        rows.append(f'<tr><td><a href="/job/{job["id"]}">{esc(job["title"])}</a>'
                    f'<div class=muted>{esc(job["company"])}</div></td><td>{outcome}</td></tr>')
        if len(rows) == 5:
            break
    if not rows:
        return "", False
    return (f'<div class=card><h2>You asked to prepare</h2><table>{"".join(rows)}</table></div>', running)


def also_listed(others: list[dict]) -> str:
    """The same role's other listings (other offices, or posted again), folded under the row."""
    if not others:
        return ""
    places = sorted({(o["location"] or "").split(";")[0].strip() for o in others} - {""})
    items = "".join(f'<li><a href="/job/{o["id"]}">{esc(o["location"] or o["title"])}</a> '
                    f'<span class=muted>· {esc((o["posted_at"] or "")[:10])} · {say(o["status"])}</span></li>'
                    for o in others)
    return (f'<details class=src><summary>Also listed {len(others)} more time{"s" if len(others) > 1 else ""}'
            f'{": " + esc(", ".join(places[:3])) if places else ""}</summary><ul style="margin:4px 0">{items}</ul></details>')


def page_search(app: Dashboard, flash: str) -> bytes:
    prefs = config.load_profile().get("preferences", {})
    threshold = config.fit_threshold({"preferences": prefs}, app.settings)
    types = prefs.get("job_types") or []

    def listed(key, sep=", "):
        return esc(sep.join(prefs.get(key) or []))

    checks = "".join(f'<label class=row style="gap:6px"><input type=checkbox name=job_types value="{t}"'
                     f'{" checked" if t in types else ""}> {label}</label>'
                     for t, label in (("internship", "Internships"), ("full_time", "Full-time")))
    checks += (f'<label class=row style="gap:6px"><input type=checkbox name=include_senior value=1'
               f'{" checked" if prefs.get("include_senior") else ""}> Include senior roles '
               f'<span class=muted>(senior, staff, principal, manager, director)</span></label>')
    chosen = sources.chosen_fields({"preferences": prefs})
    field_boxes = "".join(
        f'<label class=row style="gap:6px"><input type=checkbox name=fields value="{key}"'
        f'{" checked" if key in chosen else ""}> {label}</label>'
        for key, label in [*((k, v[0]) for k, v in sources.FIELDS.items()),
                           (sources.OTHER, "Other roles <span class=muted>(sales, operations, finance…)</span>")])
    body = f"""<h1>Search</h1>
    <form method=post action="/search"><input type=hidden name=token value="{app.token}">
    <div class=card><h2>What are you looking for?</h2>
    <p class=muted>In your own words: roles, fields, kinds of teams or companies, anything that makes a job
    right or wrong for you. Used to rank jobs and to judge fit when preparing.</p>
    <textarea name=description style="min-height:130px" placeholder="e.g. Backend or full-stack engineering roles at product-focused startups, mostly Python or Go. Data engineering is fine too. Not interested in consulting or sales roles.">{esc(prefs.get("description", ""))}</textarea>
    <p style="margin:12px 0 4px"><b>Role titles</b> <span class=muted>(comma-separated)</span></p>
    <input type=text name=roles value="{listed('roles')}"></div>

    <div class=card><h2>Filters</h2><p class=muted>Applied in code before any model call; filtered jobs show the reason.</p>
    <p style="margin:0 0 4px"><b>Fields</b> <span class=muted>(the job lists to pull; changing them refreshes the lists)</span></p>
    <div class=row style="gap:18px;margin-bottom:12px">{field_boxes}</div>
    <p style="margin:0 0 4px"><b>Job types</b></p>
    <div class=row style="gap:18px">{checks}</div>
    <p style="margin:12px 0 4px"><b>Locations</b> <span class=muted>(one per line; "Remote" means remote in the US; "any" for no filter)</span></p>
    <textarea name=locations style="min-height:70px">{listed('locations', chr(10))}</textarea>
    <p style="margin:12px 0 4px"><b>Internship seasons</b> <span class=muted>(comma-separated, e.g. Summer 2027; empty for any)</span></p>
    <input type=text name=terms value="{listed('terms')}">
    <p style="margin:12px 0 4px"><b>Only jobs posted in the last … days</b> <span class=muted>(empty for any)</span></p>
    <input type=number name=max_posting_age_days min=1 max=365 value="{esc(prefs.get('max_posting_age_days') or '')}" style="width:120px">
    <p style="margin:12px 0 4px"><b>Exclude companies</b> <span class=muted>(comma-separated)</span></p>
    <input type=text name=exclude_companies value="{listed('exclude_companies')}">
    <p style="margin:12px 0 4px"><b>Exclude titles containing</b> <span class=muted>(comma-separated words)</span></p>
    <input type=text name=exclude_title_words value="{listed('exclude_title_words')}"></div>

    <div class=card><h2>Fit threshold</h2>
    <p class=muted>0–100. Jobs scoring below this are greyed in the ranking, and a job whose fit (read
    from the full posting) falls below it isn't prepared. 80+ strong fit · 60–79 reasonable · below 60 weak.</p>
    <input type=number name=fit_threshold min=0 max=100 step=5 value="{threshold}" style="width:120px"></div>

    <div class=card><h2>Tailored resume length</h2>
    <p class=muted>Typeset in your own LaTeX style (profile/resume-templates/). Longer versions are trimmed to fit.</p>
    <select name=resume_pages style="width:auto">
      <option value="1"{" selected" if str(prefs.get("resume_pages") or 1) == "1" else ""}>One page</option>
      <option value="2"{" selected" if str(prefs.get("resume_pages") or 1) == "2" else ""}>Two pages</option>
    </select></div>
    {letter_settings(app, prefs)}
    {people_settings(prefs)}
    <button class=primary>Save</button></form>"""
    return layout(app, "/search", body, flash)


PEOPLE_HINTS = {"background": "same school or past employer: the likeliest to reply",
                "peer": "someone in this role or on the team",
                "recruiter": "best contacted once you've applied",
                "hiring_manager": "advice is mixed: some welcome it, some pass it to HR"}


def letter_settings(app: Dashboard, prefs: dict) -> str:
    from .prepare import LETTER_MODES

    mode = config.letter_mode({"preferences": prefs}, app.settings)
    options = "".join(f'<option value="{k}"{" selected" if k == mode else ""}>{label[0].upper() + label[1:]}</option>'
                      for k, label in LETTER_MODES.items())
    return (f'<div class=card><h2>Cover letters</h2><p class=muted>A tailored letter (about 250 words, your '
            f'real experience, company facts quoted from its pages) when an application has a place for one.</p>'
            f'<select name=cover_letter style="width:auto">{options}</select></div>')


def people_settings(prefs: dict) -> str:
    kinds, count = people.wanted({"preferences": prefs})
    boxes = "".join(f'<label class=row style="gap:6px"><input type=checkbox name=people_kinds value="{k}"'
                    f'{" checked" if k in kinds else ""}> {label} <span class=muted>({PEOPLE_HINTS[k]})</span></label>'
                    for k, label in people.KINDS.items())
    options = "".join(f'<option{" selected" if n == count else ""}>{n}</option>'
                      for n in range(1, people.MAX_PER_JOB + 1))
    return f"""<div class=card><h2>People to contact</h2>
    <p class=muted>Each prepared application can include a few people at the company, with a short email and
    LinkedIn note for each. Career advisers' advice: ask for their advice rather than a job, under 100 words, one
    person per company at a time, and one follow-up after a week. Nothing is sent until you open the draft in your
    own email and send it. Untick all to turn this off.</p>
    <div style="display:grid;gap:6px">{boxes}</div>
    <p style="margin:12px 0 4px"><b>People per job</b></p>
    <select name=people_per_job style="width:auto">{options}</select>
    <p style="margin:12px 0 4px"><b>When to look</b></p>
    <select name=people_when style="width:auto">{"".join(
        f'<option value="{k}"{" selected" if prefs.get("people_when", "prepared") == k else ""}>{label}</option>'
        for k, label in (("prepared", "For every prepared application"),
                         ("approved", "Only for applications you approve (uses far less of your Claude plan)")))}
    </select></div>"""


SETTLED = ("profile", "saved", "approved earlier", "you")  # Answers you already gave, filled in code.


def answer_groups(answers: list[dict], shown, editable: bool) -> str:
    """The answers, grouped by how much they need your eye. A long list of equals gets skimmed
    and approved (automation bias), so what only you can answer and what the model wrote in
    your name come first, open; what code filled from your own answers is folded away."""
    def blank(a):
        return a.get("value") in (None, "", [])

    def asked_no_ai(a):  # Drafted anyway, as you chose; gone once the words are yours.
        policy = a.get("ai_policy")
        if not policy or not str(a["source"]).startswith("model"):
            return ""
        return (f'<div class=aiflag>⚑ {"This question" if policy["where"] == "question" else "This application"} '
                f'says “{esc(policy["quote"])}” The model drafted it as you asked: rewrite it in your own words '
                f'before approving.</div>')

    def table(group):
        return '<table class=stack>' + "".join(
            f'<tr id="a-{esc(a["key"])}"><td><b>{esc(shown(a))}</b>{" *" if a["required"] else ""}'
            f'<div class=src>{esc(a["source"])}{" · " + esc(a["note"]) if a.get("note") else ""}</div>{asked_no_ai(a)}</td>'
            f'<td style="width:50%">{answer_input(a, editable)}</td></tr>' for a in group) + '</table>'

    groups = [
        ([a for a in answers if blank(a) and a["required"]], True, "Needs you",
         "Required, and nothing in your material answers them."),
        ([a for a in answers if not blank(a) and a["source"] not in SETTLED], True, "Written by the model",
         "These go to the employer in your name: read each one, and change anything that isn't how you'd say it."),
        ([a for a in answers if not blank(a) and a["source"] in SETTLED], False, "From your profile and saved answers",
         "Filled in code from what you've already told the app."),
        ([a for a in answers if blank(a) and not a["required"]], False, "Optional, left blank",
         "Nothing in your material answers these; the form accepts them empty."),
    ]
    return "".join(
        (f'<h3 class=group>{title} <span class=muted>({len(group)})</span></h3><p class=muted>{hint}</p>{table(group)}'
         if open_ else f'<details class=group><summary><b>{title}</b> <span class=muted>({len(group)})</span>'
                       f'</summary><p class=muted>{hint}</p>{table(group)}</details>')
        for group, open_, title, hint in groups if group)


def answer_input(answer: dict, editable: bool) -> str:
    """One answer's field inside the packet's single answers form (named by its key)."""
    value = answer.get("value")
    if not editable:
        return esc(", ".join(value) if isinstance(value, list) else value)
    if answer["kind"] == "file":
        return esc(value or "—")
    name = f'name="v:{esc(answer["key"])}"'
    if answer["kind"] in ("select", "multiselect") and answer["options"]:
        chosen = value if isinstance(value, list) else [value]
        multiple = " multiple" if answer["kind"] == "multiselect" else ""
        options = "".join(f'<option{" selected" if o in chosen else ""}>{esc(o)}</option>'
                          for o in [""] + answer["options"])
        field = f"<select {name}{multiple}>{options}</select>"
    elif answer["kind"] == "textarea":
        field = f"<textarea {name}>{esc(value)}</textarea>"
    else:
        field = f'<input type=text {name} value="{esc(value)}">'
    remember = (f'<label class=muted style="font-size:12px"><input type=checkbox name="r:{esc(answer["key"])}" '
                'value=1> remember for other applications</label>')
    return f'{field}<div class=row style="margin-top:4px">{remember}</div>'


def fit_card(fit: dict, flags: bool = False) -> str:
    """The fit check: score, summary and each requirement with the evidence for it."""
    reqs = "".join(f'<tr><td>{esc(r["requirement"])}{" <span class=muted>(must)</span>" if r["must_have"] else ""}</td>'
                   f'<td class="{"good" if r["met"] == "yes" else "warn" if r["met"] == "partly" else "bad"}">{r["met"]}</td>'
                   f'<td class=muted>{esc(r["evidence"])}</td></tr>' for r in fit.get("requirements", []))
    noticed = ("<p style=\"margin-bottom:4px\"><b>Also noticed</b></p><ul style=\"margin-top:0\">"
               + "".join(f"<li>{esc(f)}</li>" for f in fit["flags"]) + "</ul>") if flags and fit.get("flags") else ""
    return (f'<div class=card><h2>Fit {fit["score"]}</h2><p>{esc(fit["summary"])}</p>{noticed}'
            + (f'<table><tr><th>Requirement</th><th>Met</th><th>Evidence</th></tr>{reqs}</table>' if reqs else "")
            + "</div>")


NOT_PREPARED = {"filtered_out": "Set aside", "failed": "Preparing failed", "closed": "The posting has closed"}


def ats_card(ats: dict | None) -> str:
    """The posting's keywords in your master resume and in the tailored PDF, and what parsing found."""
    if not ats:
        return ""
    chips = lambda items, kind: " ".join(  # noqa: E731
        f'<span class="pill {kind}" title="{esc(i["importance"])}'
        f'{" · found as " + esc(i["as"]) if i.get("as") and i["as"].lower() != i["term"].lower() else ""}">{esc(i["term"])}'
        f'{" ★" if i["importance"] == "required" else ""}</span>' for i in items) or '<span class=muted>None</span>'
    before, after = ats["before"]["score"], ats["after"]["score"]
    change = after - before
    absent = ats["absent"]
    parse = "".join(f'<li class="{"good" if c["ok"] else "bad"}">{"✓" if c["ok"] else "✗"} {esc(c["check"])}'
                    f'{" <span class=muted>" + esc(c["detail"]) + "</span>" if c["detail"] and not c["ok"] else ""}</li>'
                    for c in ats["parse"])
    dropped = ('<p><b>Cut by tailoring</b> <span class=muted>(in your master resume, not in this one: worth '
               'keeping if there\'s room)</span><br>' + chips([{"term": t, "importance": next(
                   (k["importance"] for k in ats["keywords"] if k["term"] == t), "preferred")} for t in ats["dropped"]], "warn")
               + "</p>") if ats["dropped"] else ""
    return (f'<div class=card id=ats><h2>ATS keyword match: {before} → {after}'
            f'{f" <span class=muted>(+{change})</span>" if change > 0 else ""}</h2>'
            '<p class=muted>The share of the posting\'s keywords your resume shows, required ones (★) counting '
            'three times. '
            + ('"After" is read from the tailored PDF, the way an applicant tracking system reads it. '
               if ats["from_pdf"] else '"After" is the tailored resume\'s text (there was no PDF to read). ')
            + 'Recruiters search applicants by these words; no ATS rejects on a number like this, so treat it as '
            'a guide.</p>'
            f'<p><b>Matched</b><br>{chips(ats["after"]["matched"], "ok")}</p>{dropped}'
            f'<p><b>Missing from your resume</b> <span class=muted>(add one to your master resume only if you '
            f'really have it; tailoring never adds it for you)</span><br>{chips(absent, "bad")}</p>'
            f'<p style="margin-bottom:4px"><b>Parsing checks</b></p><ul style="margin-top:0;list-style:none;padding-left:0">'
            f'{parse}</ul></div>')


def description_card(job: dict, packet: dict | None = None, open_: bool = False) -> str:
    """The posting as it was read (preparing reads it), folded; or where to read it."""
    text = (packet or {}).get("description") or json.loads(job["details"] or "{}").get("description") or ""
    link = (f'<a href="{esc(job["url"])}" target=_blank rel=noopener>Open the posting on '
            f'{esc(urlsplit(job["url"]).hostname or "its site")} ↗</a>' if job["url"] else "")
    if not text:
        return (f'<div class=card><h2>Job description</h2><p class=muted style="margin:0">Not read yet: preparing '
                f'reads it. {link}</p></div>')
    return (f'<div class=card><details{" open" if open_ else ""}><summary><b>Job description</b> '
            f'<span class=muted>({len(text.split()):,} words, as read when preparing)</span></summary>'
            f'<div class=posting>{esc(text)}</div></details><p class=muted style="margin:8px 0 0">{link}</p></div>')


def not_prepared_card(app: Dashboard, job: dict) -> str:
    """Why a job you asked for wasn't prepared, and what you can do about it."""
    if job["status"] not in NOT_PREPARED:
        return ""
    buttons = []
    if actions.below_threshold(job):
        buttons.append(form(app, "/prepare-anyway", "Prepare anyway", {"job_id": job["id"]}, True))
        buttons.append('<a class=button href="/search">Change your threshold</a>')
    if job["status"] == "failed" and job["url"]:  # Most often a page it couldn't read: you can.
        buttons.append(f'<a class="button primary" target=_blank rel=noopener href="{esc(job["url"])}">'
                       'Open the posting</a>')
    buttons.append(form(app, "/requeue", "Move back to New", {"job_id": job["id"]}))
    if not setup_steps(app)[-1]["done"]:  # Getting a first application: the next match is a click away.
        buttons.insert(0, '<a class=button href="/setup#step-first">Pick another match</a>')
    hint = ("The fit check below is why: read it before deciding. Prepare anyway reuses it (no second fit "
            "check) and makes the rest of the packet." if actions.below_threshold(job) else
            "Your filters are on the Search page; after changing one, Move back to New puts the job up "
            "for preparing again." if job["status"] == "filtered_out" else "")
    trail = (f' <a href="/job/{job["id"]}/trace">How it decided</a>' if trace.runs(job["id"]) else "")
    return (f'<div class="card" id=why><h2>{NOT_PREPARED[job["status"]]}</h2>'
            f'<p style="margin:0">{esc(job["reason"] or "No reason was recorded.")}{trail}</p>'
            + (f'<p class=muted style="margin:6px 0 0">{hint}</p>' if hint else "")
            + f'<div class=row style="margin-top:10px">{" ".join(buttons)}</div></div>')


def route_card(advice: dict | None) -> str:
    """How to apply (strategy.py): the route and the signals behind it."""
    if not advice:
        return ""
    items = "".join(f'<li class="{"good" if r["good"] else "bad"}">{esc(r["text"])}</li>' for r in advice["reasons"])
    return (f'<div class=card id=route><h2>How to apply <span class="pill {advice["route"]}">{advice["label"]}</span></h2>'
            f'<p style="margin:0">{esc(advice["headline"])}</p>{f"<ul class=signals>{items}</ul>" if items else ""}'
            '<p class=muted style="margin:8px 0 0;font-size:13px">Decided in code from the posting\'s dates, your '
            'applications and the people found. In Lever\'s 2016 data, referred candidates were hired about 9 times as often as cold '
            'applicants, and postings open for months or posted again are more often not hiring.</p></div>')


def first_read_card(app: Dashboard, job: dict, packet: dict) -> str:
    """A hiring manager's quick first read of the packet (first_read.py), and a way to ask again."""
    read = packet.get("first_read")
    running = any(t["kind"] == "first_read" and t["job_id"] == job["id"] and t["status"] in ("queued", "running")
                  for t in app.tracker.tasks(30))
    editable = job["status"] in ("prepared", "approved", "needs_you")
    again = ('<span class=muted><span class=spin></span> Reading it…</span>' if running else
             form(app, "/first-read", "Read it again" if read else "Read it as the hiring manager",
                  {"job_id": job["id"]}) if editable else "")
    intro = ('<p class=muted style="margin:0 0 8px">A different model reads the finished application the way the '
             'person deciding will, on a quick first pass. Each quoted line is checked to be in your '
             'application. Nothing is changed for you; edit below or ask the assistant.</p>')
    if not read or read.get("error"):
        why = f'<p class=muted>Not read: {esc(read["error"])}</p>' if read else ""
        return f'<div class=card id=first-read><h2>A hiring manager\'s first read</h2>{intro}{why}{again}</div>'
    stale = read["basis"] != first_read.basis(packet)
    concerns = "".join(
        f'<div class=concern><span class=muted>{esc(c["where"].replace("_", " "))}</span><q>{esc(c["quote"])}</q>'
        f'<div>{esc(c["problem"])}</div><div class=muted><b>Try:</b> {esc(c["fix"])}</div></div>'
        for c in read["concerns"])
    return (f'<div class=card id=first-read><h2>A hiring manager\'s first read '
            f'<span class="pill {read["pile"]}">{first_read.PILES[read["pile"]]}</span></h2>{intro}'
            + ('<p class=warn><b>Read before your latest edits:</b> read it again to see if they helped.</p>'
               if stale else "")
            + f'<p><b>What they\'d remember:</b> {esc(read["remembered"])}</p>'
            + (f'<p><b>What they looked for and didn\'t find:</b> {esc(read["missing"])}</p>' if read["missing"] else "")
            + (concerns or '<p class=muted>Nothing in it hurts the application.</p>')
            + f'<div class=row style="margin-top:8px">{again}<span class=muted style="font-size:12px">'
            f'{esc(read.get("model") or "")} · {esc(read["read_at"][:10])}</span></div></div>')


def prepare_progress(app: Dashboard, job_id: int) -> dict | None:
    """Where a running Prepare is, from its trace as it's written: {"waiting": n tasks ahead} while
    queued, else {"done": [step...], "current": step, "next": [names], "seconds": total}; None if not preparing."""
    import time

    from .prepare import STEPS

    tasks = app.tracker.tasks(40)
    task = next((t for t in tasks if t["kind"] in PREPARES and t["job_id"] == job_id
                 and t["status"] in ("queued", "running", "stopping", "waiting")), None)
    if task is None:
        return None
    if task["status"] == "queued":
        from .worker import OWN_LANE

        ahead = sum(t["status"] in ("queued", "running") and t["id"] < task["id"] and t["kind"] not in OWN_LANE
                    for t in tasks)
        return {"waiting": ahead, "task": task["id"]}
    entries = trace.read(trace.runs(job_id)[0]) if trace.runs(job_id) else []
    if not entries or entries[0].get("kind") not in PREPARES or entries[-1]["type"] == "end_run":
        return {"done": [], "current": None, "next": list(STEPS), "seconds": 0, "task": task["id"]}
    steps = [n for n in trace.tree(entries)["root"]["children"] if n["type"] == "step"]
    done = [n for n in steps if n.get("done")]
    current = next((n for n in steps if not n.get("done")), None)
    if current:
        current = {**current, "seconds": time.time() - current["t"]}
    reached = [STEPS.index(n["name"]) for n in steps if n["name"] in STEPS]
    return {"done": done, "current": current, "next": [s for s in STEPS[max(reached, default=-1) + 1:]],
            "seconds": time.time() - entries[0]["t"], "task": task["id"],
            "question": task["question"] if task["status"] == "waiting" else None}


def progress_card(app: Dashboard, job_id: int) -> str:
    """Prepare's steps ticking off: done (with what each found), running now, and still to come."""
    state = prepare_progress(app, job_id)
    if state is None:
        return ""
    stop = ('<span class=muted><span class=spin></span> Stopping after this step…</span>'
            if app.tracker.stop_asked(state["task"]) else form(app, "/stop-task", "Stop", {"task_id": state["task"]}))
    if "waiting" in state:
        ahead = state["waiting"]
        return ('<div class=card><div class=row><span><span class=spin></span> <b>Queued to prepare.</b> <span class=muted>'
                + (f'{ahead} task(s) ahead of it.' if ahead else 'Starting…') + f'</span></span>{stop}</div></div>')
    rows = [f'<li class=done><span class=mark>✓</span><span><b>{esc(n["name"])}</b>'
            f'{" · <span class=muted>" + esc(n.get("summary") or "") + "</span>" if n.get("summary") else ""}'
            f'{" · <span class=bad>" + esc(n["error"][:200]) + "</span>" if n.get("error") else ""}</span>'
            f'<span class=t>{seconds_text(n.get("seconds"))}</span></li>' for n in state["done"]]
    if state["current"]:
        rows.append(f'<li><span class=mark><span class=spin></span></span><b>{esc(state["current"]["name"])}…</b>'
                    f'<span class=t>{seconds_text(state["current"]["seconds"])}</span></li>')
    if state.get("question"):  # The agent is waiting on you: ask here, not only on Today.
        rows.append('<li><span class=mark>?</span><div class="flash warn" style="margin:0;flex:1"><b>Waiting for your '
                    f'answer:</b> {esc(state["question"])}'
                    + form(app, "/reply", "Send", {"task_id": state["task"]}, True,
                           '<input type=text name=answer autofocus style="max-width:260px;margin:8px 8px 0 0">')
                    + '<div class=muted style="font-size:13px">No reply within 15 minutes stops this run.</div></div></li>')
    rows += [f'<li class=next><span class=mark>·</span>{esc(name)}</li>' for name in state["next"]]
    return (f'<div class=card><h2><span class=spin></span> Preparing <span class=muted style="font-weight:400;'
            f'font-size:14px">{seconds_text(state["seconds"])} so far · usually a few minutes</span></h2>'
            '<p class=muted style="margin:0">Each step appears as it finishes. Steps that aren\'t needed for this '
            f'job are skipped. <a href="/job/{job_id}/trace">Every model request and check</a>.</p>'
            f'<ul class=progress>{"".join(rows)}</ul>'
            f'<div class=row style="margin-top:8px">{stop}<span class=muted style="font-size:13px">Stops after the '
            'step running now; the job goes back to New.</span></div></div>')


def decision_bar(job: dict, packet: dict, advice: dict | None, blockers: int, needs: int) -> str:
    """The decision at a glance: how to apply, the hiring manager's read, fit, and whether it's ready."""
    def tile(href, key, value, small, kind=""):
        return (f'<a href="{href}" class="{kind}"><div class=k>{key}</div><div class=v>{value}</div>'
                f'<div class=s>{esc(small)}</div></a>')

    def short(text, n=110):
        return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"

    tiles = []
    if advice:
        said = advice["headline"].removeprefix("Apply: ")  # The pill already says Apply.
        tiles.append(tile("#t-review", "How to apply", f'<span class="pill {advice["route"]}">{advice["label"]}</span>',
                          short(said[0].upper() + said[1:])))
    read = packet.get("first_read") or {}
    tiles.append(tile("#t-review", "Hiring manager's read",
                      f'<span class="pill {read["pile"]}">{first_read.PILES[read["pile"]]}</span>' if read.get("pile")
                      else '<span class=muted>Not read yet</span>',
                      short(read["remembered"]) if read.get("pile") else "A quick first pass, before you approve."))
    fit = packet["fit"]
    met = sum(r["met"] == "yes" for r in fit.get("requirements", []))
    band = "b-high" if fit["score"] >= 80 else "b-mid" if fit["score"] >= 60 else "b-low"
    tiles.append(tile("#t-fit", "Fit", f'<span class="score {band}">{fit["score"]}</span>',
                      f'{met} of {len(fit.get("requirements", []))} requirements met'))
    ats = packet.get("ats")
    if ats:
        after = ats["after"]["score"]
        band = "b-high" if after >= 75 else "b-mid" if after >= 50 else "b-low"
        tiles.append(tile("#ats", "ATS keyword match",
                          f'<span class=muted>{ats["before"]["score"]} →</span> <span class="score {band}">{after}</span>',
                          f'{len(ats["after"]["matched"])} of {len(ats["keywords"])} keywords, before → after tailoring'))
    if job["status"] == "submitted":
        state = ("Applied", f'{(job["submitted_at"] or "")[:10]} · {job["outcome"] or "applied"}', "ok")
    elif needs:
        state = (f"{needs} question(s) need you", "Answer them before approving.", "todo")
    elif blockers:
        state = (f"{blockers} thing(s) to check", "Listed above.", "todo")
    elif job["status"] == "approved":
        state = ("Approved", "Ready to submit.", "ok")
    elif job["status"] in ("prepared", "needs_you"):
        state = ("Ready to submit", "Every required answer is filled.", "ok")
    else:
        state = (say(job["status"]), job["reason"] or "", "")
    tiles.append(tile("#t-application", "Application", state[0], state[1], state[2]))
    return f'<div class=decide>{"".join(tiles)}</div>'


def tabbed(panels: list[tuple[str, str, str]], default: str) -> str:
    """Tabs over panels [(id, label, html)]: the link's #t-<id> shows its panel (CSS :target), and a
    link into a panel (#a-key, #people) opens that panel."""
    bar = "".join(f'<a class="tab{" default" if pid == default else ""}" href="#t-{pid}">{label}</a>'
                  for pid, label, _ in panels)
    body = "".join(f'<section class="panel{" default" if pid == default else ""}" id="t-{pid}">{html}</section>'
                   for pid, _, html in panels)
    return f'<div class=tabbed><div class="tabs tabbar">{bar}</div>{body}</div>'


def prepare_button(app: Dashboard, job: dict, primary: bool = False) -> str:
    """Coded systems prepare directly; others are filled by the browser agent (slower)."""
    if job["ats"] in systems.SUPPORTED:
        return form(app, "/prepare", "Prepare", {"job_id": job["id"]}, primary)
    return form(app, "/prepare", "Prepare (agent)", {"job_id": job["id"]}, primary).replace(
        "<button", '<button title="No coded filler for this site: a browser agent fills the form"', 1)


# Why a job is waiting on you or didn't go ahead, in a few words, from its status and reason.
# (pattern, group, what to do); the first that matches wins.
WAITING_KINDS = [
    (r"^Apply yourself|CAPTCHA at submit", "Apply yourself (CAPTCHA)",
     "Open Apply yourself on the job: open the form, copy and paste the letter and answers, upload the resume."),
    (r"captcha|human.?(check|verification)|slide right|are you a robot", "CAPTCHA (older run)",
     "Prepare again: Job Agent now stops at a CAPTCHA and makes everything for you to apply yourself."),
    (r"verification code|one.?time|\botp\b|code (was )?sent", "Verification code (OTP)",
     "Prepare again with your email open: type the code on Today when it asks."),
    (r"needs an account|create one|sign.?in|log.?in|password", "Account or sign-in needed",
     "Prepare again and reply yes to let it create the account (the password is stored for you)."),
    (r"browser has been closed|TargetClosed|worker stopped", "Interrupted",
     "Nothing's wrong with the job: prepare it again."),
]
STOPPED_KINDS = [
    (r"^Local pre-check", "Set aside by the local pre-check", "Prepare anyway runs Claude's full fit check."),
    (r"below your threshold", "Low fit (Claude's check)", "Open one to see why; Prepare anyway if you disagree."),
    (r"sponsor|citizen|clearance|authoriz", "Work authorization or clearance", "Only if the posting is wrong about it."),
    (r"429|too many requests", "Site busy (asked to slow down)", "Retry later: it usually works on a second try."),
    (r"403|forbidden|turns away automated", "Site blocked automated reading", "Apply on the site yourself, or retry later."),
    (r"not found|returns 410|closed|no longer", "Posting closed", "Nothing to do."),
    (r"couldn't read|never mentions|couldn't find this job", "Couldn't read the posting", "Open the posting: it may have moved."),
    (r"name_not_resolved|timeout|timed out|net::", "Site didn't load", "Retry later."),
    (r"filter|season|location|degree|senior|excluded|company limit|per-company", "Your filters or limits", "Change Search to include them."),
]


def kind_of(job: dict) -> tuple[str, str]:
    """(group, what to do) for a job waiting on you or set aside."""
    reason, status = job["reason"] or "", job["status"]
    if status == "rejected":
        return "You dropped it", "Move back to New to reconsider."
    if status == "skipped":
        return "Not interested", "Move back to New to reconsider."
    if status == "closed":
        return "Posting closed", "Nothing to do."
    table = WAITING_KINDS if status == "needs_you" else STOPPED_KINDS
    for pattern, group, todo in table:
        if re.search(pattern, reason, re.I):
            return group, todo
    if status == "needs_you":
        return ("Questions to answer", "Answer them on the job page.") if "question" in reason.lower() else (
            "Other", "Open it to see what it asked.")
    return ("Something went wrong" if status == "failed" else "Other"), "Open it to see the details."


def what_happened(app: Dashboard, job: dict, packet: dict | None = None) -> tuple[str, str]:
    """(tone, sentence): what happened to this application, in plain words: whether its form is
    filled, whether it was submitted, or why it stopped. tone: ok, todo, bad, quiet."""
    from . import systems

    status, reason = job["status"], job["reason"] or ""
    if packet is None and status in ("prepared", "approved", "needs_you", "submitting", "submitted"):
        packet = packets.load(job)
    site = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workday": "Workday"}.get(
        job["ats"] or "", "the company's site")
    if status == "submitted":
        when = (job["submitted_at"] or "")[:16].replace("T", " ")
        shot = ((packet or {}).get("submission") or {}).get("screenshot")
        via = "by you, outside the app" if job.get("applied_via") == "you" else f"on {site}"
        return "ok", (f"Submitted {via}" + (f" on {when} UTC" if when else "")
                      + (f' · <a target=_blank href="/file?path={esc(shot)}">confirmation screenshot</a>' if shot else "") + ".")
    if status == "submitting":
        return "todo", f"Submitting on {site} now: watch Job Agent's Chrome window."
    if status == "approved":
        return "todo", "Approved, not submitted yet: open the final check and press Submit."
    if status in ("prepared", "needs_you") and packet and packet.get("apply_yourself"):
        docs = packet.get("documents") or {}
        made = ["tailored resume"] + (["cover letter"] if docs.get("cover_letter") else [])
        return "todo", (f"{esc(packet['apply_yourself'])} Made for you to apply yourself: {' and '.join(made)} ready, "
                        f'<a href="/job/{job["id"]}/apply">copy and paste →</a>. Not submitted.')
    if status in ("prepared", "needs_you") and packet:
        docs = packet.get("documents") or {}
        made = ["tailored resume"] + (["cover letter"] if docs.get("cover_letter") else [])
        filled = sum(1 for a in packet["answers"] if a.get("value") not in (None, "", []))
        missing = len(packets.missing(packet))
        where = (f"Form filled on {site} up to the final Submit button" if packet.get("recording") else
                 f"Application filled in for {site} ({filled} answers)")
        if status == "needs_you":
            group, todo = kind_of(job)
            return "todo", f"{where}, then stopped: {group.lower()}. {todo} Not submitted."
        if missing:
            return "todo", f"{where}; {missing} question(s) need your answer. Not submitted."
        return "ok", f"Ready for your review: {' and '.join(made)} made, {where.lower()}. Not submitted."
    if status == "needs_you":
        group, todo = kind_of(job)
        return "todo", f"Stopped before the form was filled: {group.lower()}. {todo}"
    if status == "preparing":
        state = prepare_progress(app, job["id"]) or {}
        return "quiet", "Being prepared now" + (f": {state['current']['name'].lower()}…" if state.get("current") else ".")
    if status == "filtered_out":
        return "quiet", f"Set aside, nothing filled in: {reason or 'your filters'}"
    if status == "failed":
        group, todo = kind_of(job)
        return "bad", f"Couldn't finish ({group.lower()}): nothing submitted. {todo}"
    if status == "closed":
        return "quiet", "The posting closed: nothing to do."
    if status in ("rejected", "skipped"):
        return "quiet", "You dropped it: nothing submitted."
    return "quiet", reason or "Not prepared yet."


def results_card(app: Dashboard, limit: int = 14) -> str:
    """The latest applications that moved, each with what came of it."""
    rows = [dict(r) for r in app.tracker.db.execute(
        "SELECT * FROM jobs WHERE status NOT IN ('found') AND updated_at >= datetime('now', '-3 days') "
        "ORDER BY updated_at DESC LIMIT ?", (limit,))]
    if not rows:
        return ""
    items = []
    for job in rows:
        tone, said = what_happened(app, job)
        pay = salary.short(json.loads(job["details"] or "{}").get("salary"))
        items.append(f'<li class="res {tone}"><div><a href="/job/{job["id"]}"><b>{esc(job["title"][:80])}</b></a> '
                     f'<span class=muted>· {esc(job["company"])}{f" · {esc(pay)}" if pay else ""}</span></div>'
                     f'<div class=said>{said}</div></li>')
    return (f'<div class="card results"><div class=row style="justify-content:space-between"><h2 style="margin:0">'
            f'Latest results</h2><a href="/status">everything, by status →</a></div><ul class=plain>{"".join(items)}</ul></div>')


def page_status(app: Dashboard, flash: str) -> bytes:
    """Every job you've started, by where it is: in progress, waiting on you (and for what),
    ready to review, approved, applied, and what didn't go ahead and why."""
    from collections import defaultdict

    t = app.tracker
    db = t.db
    queued = db.execute("SELECT COUNT(*) FROM tasks WHERE kind IN ('prepare','link') AND status = 'queued'").fetchone()[0]
    held = db.execute(f"SELECT COUNT(*) FROM tasks WHERE status = 'stopped' AND result LIKE '{HELD}%'").fetchone()[0]
    preparing = t.with_status("preparing")
    waiting = t.with_status("needs_you")
    ready, blanks = [], []
    for job in t.with_status("prepared"):
        packet = packets.load(job)
        (blanks if packet and packets.missing(packet) else ready).append(job)
    approved = t.with_status("approved", "submitting")
    applied = t.with_status("submitted")
    stopped = [j for j in t.with_status("failed", "closed", "rejected") if j["reason"] or j["status"] != "failed"]
    stopped += [j for j in t.with_status("filtered_out") if (j["fit_score"] is not None or (j["reason"] or "").startswith("Local"))]

    def link(job, extra=""):
        pay = salary.short(json.loads(job["details"] or "{}").get("salary"))
        tone, said = what_happened(app, job)
        return (f'<li class="res {tone}"><a href="/job/{job["id"]}">{esc(job["title"][:70])}</a> <span class=muted>· {esc(job["company"])}'
                f'{f" · {esc(pay)}" if pay else ""}</span><div class=said>{said}</div></li>')

    def column(title, count, tone, body, href=""):
        more = f'<a href="{href}">open →</a>' if href else ""
        return (f'<div class="card lane {tone}"><div class=row style="justify-content:space-between"><h2>{title}</h2>'
                f'<span class=count>{count}</span></div>{body}<div class=more>{more}</div></div>')

    def grouped(jobs, retry=False):
        groups = defaultdict(list)
        for job in jobs:
            groups[kind_of(job)].append(job)
        out = []
        for (group, todo), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            items.sort(key=lambda j: -(j["fit_score"] or 0))
            again = ""
            if retry and group in ("Site busy (asked to slow down)", "Site didn't load", "Interrupted"):
                again = form(app, "/retry-group", f"Retry {len(items)}", {"ids": ",".join(str(j["id"]) for j in items)})
            out.append(f'<details class=group><summary><b>{esc(group)}</b> <span class=count>{len(items)}</span>'
                       f'<span class=muted> · {esc(todo)}</span></summary>{again}<ul class=plain>'
                       + "".join(link(j) for j in items[:60])
                       + (f'<li class=muted>…and {len(items) - 60} more</li>' if len(items) > 60 else "") + "</ul></details>")
        return "".join(out) or '<p class=muted>None.</p>'

    def listed(jobs, n=6):
        jobs = sorted(jobs, key=lambda j: -(j["fit_score"] or 0))
        return ('<ul class=plain>' + "".join(link(j, f' · fit {j["fit_score"]}' if j["fit_score"] else "") for j in jobs[:n])
                + (f'<li class=muted>…and {len(jobs) - n} more</li>' if len(jobs) > n else "") + "</ul>") if jobs else '<p class=muted>None.</p>'

    flow = (f'<div class=flow><span><b>{len(preparing) + queued}</b> being prepared</span>→'
            f'<span><b>{len(waiting) + len(blanks)}</b> waiting on you</span>→<span><b>{len(ready)}</b> ready to review</span>→'
            f'<span><b>{len(approved)}</b> approved</span>→<span><b>{len(applied)}</b> applied</span></div>')
    progress = (f'<p class=muted>{len(preparing)} preparing now, {queued} queued'
                + (f', {held} on hold (<a href="/">resume on Today</a>)' if held else "") + ".</p>")
    body = f"""<div class=pagehead><h1>Status</h1><p class=muted>Every job you've started, by where it is.</p></div>
    {flow}
    <div class=lanes>
    {column("Being prepared", len(preparing) + queued, "", progress + listed(preparing))}
    {column("Waiting on you", len(waiting) + len(blanks), "todo",
            (f'<details class=group open><summary><b>Questions to answer</b> <span class=count>{len(blanks)}</span>'
             f'<span class=muted> · answer on the job page, or set your school dates once on the queue</span></summary>'
             f'{listed(blanks, 8)}</details>' if blanks else "") + grouped(waiting), "/queue?show=answer")}
    {column("Ready to submit", len(ready), "ok", '<p class=muted>Open each, read it, press Submit.</p>' + listed(ready, 8), "/queue?show=ready")}
    {column("Submitting", len(approved), "ok", listed(approved, 8), "/queue?show=approved")}
    {column("Applied", len(applied), "", listed(applied, 8), "/applications")}
    </div>
    <div class="card lane stopped"><div class=row style="justify-content:space-between"><h2>Didn't go ahead</h2>
    <span class=count>{len(stopped)}</span></div><p class=muted style="margin-top:0">Grouped by why. Open a group
    for the jobs and their reasons.</p>{grouped(stopped, retry=True)}</div>"""
    return layout(app, "/status", body, flash, refresh=bool(preparing))


STEPS = ("Answer the questions", "Review and approve", "Final check and submit")


def steps_line(at: int, done: bool = False) -> str:
    """Where this application is: 1 Answer · 2 Review · 3 Submit."""
    parts = []
    for i, name in enumerate(STEPS, 1):
        state = "done" if i < at or done else "now" if i == at else ""
        parts.append(f'<span class="step {state}"><b>{"✓" if state == "done" else i}</b> {name}</span>')
    return f'<div class=steps>{"".join(parts)}</div>'


def change_box(app: Dashboard, job: dict) -> str:
    """Tell the model what to change; it rewrites the resume and letter with your note."""
    return (f'<details class=changes><summary>Request changes</summary>'
            f'<form method=post action="/revise"><input type=hidden name=token value="{app.token}">'
            f'<input type=hidden name=job_id value="{job["id"]}"><textarea name=note rows=3 required '
            'placeholder="e.g. Lead with the YOLO pothole project, cut the hackathon line, make the letter warmer and '
            'shorter, mention the NYC location."></textarea><div class=row style="margin-top:8px">'
            '<button class=primary>Make these changes</button><span class=muted>Claude rewrites the resume and cover '
            'letter with your note (a few minutes). Your own edits to answers are kept. You review it again '
            'after.</span></div></form></details>')


def next_step(app: Dashboard, job: dict, packet: dict, problems: list, warn: list) -> str:
    """One clear thing to do next, with what each button does said beside it."""
    status, jid = job["status"], job["id"]
    if status == "submitted":
        return steps_line(3, done=True)
    if status == "submitting":
        return steps_line(3) + '<div class="card nextstep"><b>Submitting now.</b> <span class=muted>Watch the Chrome window.</span></div>'
    if status == "needs_you" and not problems:
        return (steps_line(2) + f'<div class="card nextstep"><h2>Waiting for you</h2><p>{esc(job["reason"] or "")}</p>'
                '<div class=row>' + form(app, "/resolve", "It's fine now: back to review", {"job_id": jid, "outcome": "prepared"}, True)
                + form(app, "/resolve", "It went through", {"job_id": jid, "outcome": "submitted"})
                + form(app, "/resolve", "Give up on it", {"job_id": jid, "outcome": "failed"}) + "</div></div>")
    if status not in ("prepared", "approved", "needs_you"):
        return ""
    if problems:
        return (steps_line(1) + f'<div class="card nextstep"><h2>Step 1: answer {len(problems)} question(s)</h2>'
                '<p class=muted style="margin-top:0">Fill them in the Application tab below and press Save changes. '
                'Or let Claude draft them from your profile and resume; you check them after.</p><div class=row>'
                + form(app, "/draft", "Draft them with Claude", {"job_id": jid}, True) + '<a class=button href="#t-application">Answer them myself</a>'
                + "</div>" + change_box(app, job) + "</div>")
    if status == "approved":
        return (steps_line(3) + '<div class="card nextstep"><h2>Step 3: final check, then submit</h2>'
                '<p class=muted style="margin-top:0">You approved this version. See exactly what will be sent (resume, '
                'cover letter, every answer) and submit from there.</p><div class=row>'
                f'<a class="button primary" href="/job/{jid}/final">Open the final check</a>'
                + form(app, "/unapprove", "Back to editing", {"job_id": jid}) + "</div>" + change_box(app, job) + "</div>")
    blocked = " ".join(w for w in warn)
    return (steps_line(2) + '<div class="card nextstep"><h2>Step 2: review, then approve</h2>'
            '<p class=muted style="margin-top:0">Read the resume and cover letter (buttons below) and the answers. '
            'Change anything by hand, or ask Claude to. <b>Approve</b> locks this exact version; nothing is sent until '
            'you press Submit on the final check.</p><div class=row>'
            + (form(app, "/approve", "Approve this version", {"ids": jid}, True) if not blocked else
               '<span class=warn>Fix what\'s flagged above before approving.</span>')
            + "</div>" + change_box(app, job) + "</div>")


def profile_answers(profile: dict, job: dict) -> list[tuple[str, str]]:
    """What most forms ask, from your profile, for a form Job Agent never saw (a CAPTCHA stopped it)."""
    contact, auth, eeo = profile.get("contact", {}), profile.get("work_authorization", {}), profile.get("eeo", {})
    school = (profile.get("education") or [{}])[0]
    first, _, last = (contact.get("name") or "").partition(" ")
    yes = lambda v: "Yes" if v is True else "No" if v is False else (v or "")  # noqa: E731
    rows = [("First name", contact.get("first_name") or first), ("Last name", contact.get("last_name") or last),
            ("Email", contact.get("email")), ("Phone", contact.get("phone")), ("Current location", contact.get("location")),
            ("LinkedIn", contact.get("linkedin")), ("Website", contact.get("website")), ("GitHub", contact.get("github")),
            ("School", school.get("school")), ("Degree", " ".join(x for x in (school.get("degree"), school.get("major")) if x)),
            ("Graduation", school.get("graduation")),
            ("Authorized to work in the US", yes(auth.get("authorized_in_us"))),
            ("Need sponsorship now or in the future", yes(auth.get("requires_sponsorship_future"))),
            ("How did you hear about this job", f'{job["company"]} careers page'),
            ("Gender", eeo.get("gender")), ("Race / ethnicity", eeo.get("race_ethnicity")),
            ("Hispanic or Latino", eeo.get("hispanic_latino")), ("Veteran", eeo.get("veteran_status")),
            ("Disability", eeo.get("disability_status"))]
    return [(k, str(v)) for k, v in rows if v not in (None, "")]


def page_apply_yourself(app: Dashboard, job_id: int, flash: str) -> bytes:
    """Everything to apply by hand, each piece one click from your clipboard: for a site with a CAPTCHA
    (Job Agent never solves or waits on one) or any you'd rather do yourself."""
    job = app.tracker.get(job_id)
    packet = packets.load(job) if job else None
    if not job or not packet:
        return layout(app, "/status", "<h1>Nothing made for this job yet</h1>")
    if job["status"] == "submitted":
        return layout(app, "/applications", f'<h1>{esc(job["title"])}</h1><div class="flash ok">Already submitted.</div>')
    docs = packet.get("documents") or {}
    resume, letter = docs.get("resume") or {}, docs.get("cover_letter") or {}
    copy = lambda value: f'<button class="copy small" data-v="{esc(value)}">Copy</button>'  # noqa: E731
    shown = labeler(packet["answers"], config.load_profile())
    letter_box = lambda a: answers.is_cover_letter(a) or re.search(r"cover.?letter", f'{a["key"]} {a["label"]}', re.I)  # noqa: E731
    typed = next((str(a["value"]) for a in packet["answers"] if letter_box(a) and isinstance(a.get("value"), str)
                  and len(a["value"]) > 200), "")
    rows = [(shown(a), ", ".join(a["value"]) if isinstance(a["value"], list) else str(a["value"]))
            for a in packet["answers"] if a.get("kind") != "file" and not letter_box(a)
            and a.get("value") not in (None, "", [], "-", "—", "N/A")]
    from_form = bool(rows)
    if not rows:
        rows = profile_answers(config.load_profile(), job)
    table = "".join(f'<tr><td>{esc(k)}</td><td class=val>{esc(v)}</td><td>{copy(v)}</td></tr>' for k, v in rows)
    text = (Path(letter["markdown"]).read_text(encoding="utf-8") if letter.get("markdown") and Path(letter["markdown"]).exists()
            else typed)
    why = packet.get("apply_yourself")
    apply_url = (packet.get("job") or {}).get("apply_url") or job["url"]
    pay = salary.short(json.loads(job["details"] or "{}").get("salary"))
    letter_card = (f'<div class=card><div class=row style="justify-content:space-between"><h2 style="margin:0">2. Cover letter</h2>'
                   f'<span><button class="copy primary" data-from="letter-text">Copy the letter</button> '
                   + (f'<a class="button small" target=_blank href="/file?path={esc(letter["pdf"])}">PDF ↗</a>' if letter.get("pdf") else "")
                   + '</span></div>'
                   f'<textarea id=letter-text readonly rows=14 style="width:100%;margin-top:10px">{esc(text)}</textarea>'
                   f'<p class=muted>Paste it into the letter box, or upload the PDF where the form asks for a file.</p></div>'
                   if text else '<div class=card><h2>2. Cover letter</h2><p class=muted>None was made for this job '
                   '(the form had no place for one). Leave it out, or ask on the job page for one.</p></div>')
    body = f"""<p class=muted><a href="/job/{job_id}">← back to the application</a></p>
    <h1>Apply yourself: {esc(job["title"])}</h1>
    <p class=muted>{esc(job["company"])} · {esc(job["location"] or "")}{f" · <b>{esc(pay)}</b>" if pay else ""}</p>
    {f'<div class="outcome todo"><b>Why you:</b> {esc(why)} Everything is ready below: copy, paste, submit.</div>' if why else ""}
    <div class=card><div class=row style="justify-content:space-between"><h2 style="margin:0">1. Open the application and upload your resume</h2>
    <span><a class="button primary" target=_blank rel=noopener href="{esc(apply_url)}">Open the application ↗</a>
    {f'<a class="button" download href="/file?path={esc(resume["pdf"])}">Download resume PDF</a>' if resume.get("pdf") else ""}</span></div>
    {f'<p class=muted>File: <code>{esc(resume["pdf"])}</code> <button class="copy small" data-v="{esc(resume["pdf"])}">Copy path</button> (paste it in the file picker with ⌘⇧G)</p>' if resume.get("pdf") else ""}</div>
    {letter_card}
    <div class=card><h2>3. Answers</h2><p class=muted>{"The answers drafted for this form." if from_form else
        "Job Agent couldn't see this form, so these are the answers most forms ask, from your profile. Anything else: write it there, or ask the assistant."}</p>
    <table class="compact copytable">{table}</table></div>
    <div class="actionbar final"><span class=muted>Submitted it?</span> {form(app, "/mark-applied", "I applied to this", {"job_id": job_id}, True)}</div>
    <script src="/copy.js"></script>"""
    return layout(app, "/status", body, flash, title=f"Apply yourself · {job['title']}")


def page_final(app: Dashboard, job_id: int, flash: str) -> bytes:
    """What will be sent, all of it, and the one Submit button."""
    from . import systems

    job = app.tracker.get(job_id)
    packet = packets.load(job) if job else None
    if not job or not packet:
        return layout(app, "/queue", "<h1>No application to check</h1>")
    if job["status"] != "approved":
        return layout(app, "/queue", f'<h1>{esc(job["title"])}</h1><div class="flash warn">This application is '
                      f'{esc(say(job["status"]))}, not approved: <a href="/job/{job_id}">open it</a> to approve it first.</div>')
    docs = packet.get("documents") or {}
    frames = "".join(
        f'<div class="card doc"><div class=row style="justify-content:space-between"><h2 style="margin:0">'
        f'{"Resume" if kind == "resume" else "Cover letter"}</h2><a target=_blank href="/file?path={esc(d["pdf"])}">'
        f'open full size ↗</a></div><iframe src="/file?path={esc(d["pdf"])}#view=FitH" title="{kind}"></iframe></div>'
        for kind, d in docs.items() if d and d.get("pdf"))
    shown = labeler(packet["answers"], config.load_profile())
    rows = "".join(
        f'<tr><td>{esc(shown(a))}{" *" if a["required"] else ""}</td><td>{esc(", ".join(a["value"]) if isinstance(a["value"], list) else a["value"] if a["value"] not in (None, "") else "—")}</td></tr>'
        for a in packet["answers"] if a.get("kind") != "file" and not answers.is_cover_letter(a))
    auto = (job["ats"] in systems.SUPPORTED or bool(packet.get("recording"))) and not packet.get("apply_yourself")
    how = ("Job Agent opens the form in its Chrome window, fills it with exactly these answers and files, and "
           "presses Submit. Keep the window open; it takes a minute or two." if auto else
           "This site isn't one Job Agent can submit to: open the posting and apply with these files and answers.")
    pay = salary.short(json.loads(job["details"] or "{}").get("salary"))
    body = f"""<p class=muted><a href="/job/{job_id}">← back to the application</a></p>
    <h1>Final check: {esc(job["title"])}</h1>
    <p class=muted>{esc(job["company"])} · {esc(job["location"] or "")}{f" · <b>{esc(pay)}</b>" if pay else ""} ·
    <a href="{esc(job["url"])}" target=_blank rel=noopener>the posting ↗</a></p>
    {steps_line(3)}
    <div class=docs>{frames or '<div class=card>No documents.</div>'}</div>
    <div class=card><h2>Every answer that will be sent</h2><table class=compact>{rows}</table></div>
    <div class="actionbar final">{form(app, "/submit", "Submit this application", {"ids": job_id}, True) if auto else
        f'<a class="button primary" href="/job/{job_id}/apply">Apply yourself: copy and paste →</a>'}
    {f'<a class="button" href="/job/{job_id}/apply">Or apply yourself</a>' if auto else ""}
    {form(app, "/unapprove", "Something's wrong: back to editing", {"job_id": job_id})}
    <span class=muted>{how}</span></div>"""
    return layout(app, "/queue", body, flash, title=f"Final check · {job['title']}")


def page_review(app: Dashboard, job_id: int, flash: str) -> bytes:
    """One application, one decision: the documents and answers exactly as they'll be sent, the
    people to write to with their messages, and one bar: Submit, Request changes, Apply yourself,
    or Don't apply. Submitting is the approval: you've just read everything it will send."""
    from . import systems

    job = app.tracker.get(job_id)
    packet = packets.load(job)
    docs = packet.get("documents") or {}
    missing = packets.missing(packet)
    yourself = packet.get("apply_yourself")
    auto = (job["ats"] in systems.SUPPORTED or bool(packet.get("recording"))) and not yourself
    profile = config.load_profile()
    shown = labeler(packet["answers"], profile)
    pay = salary.short(json.loads(job["details"] or "{}").get("salary"))
    tone, said = what_happened(app, job, packet)
    fit = (packet.get("fit") or {}).get("score")
    ats = ((packet.get("ats") or {}).get("after") or {}).get("score")
    pile = first_read.PILES.get((packet.get("first_read") or {}).get("pile"), "")
    chips = " ".join(x for x in (
        f'<span class=chip>Fit <b>{fit}</b></span>' if fit is not None else "",
        f'<span class=chip>ATS <b>{ats}</b></span>' if ats is not None else "",
        f'<span class=chip>First read: <b>{esc(pile)}</b></span>' if pile else "",
        f'<a class=chip href="/job/{job_id}?details=1">Why: fit and research →</a>',
        f'<a class=chip href="/job/{job_id}/trace">How it was made →</a>'))
    hidden = f'<input type=hidden name=token value="{app.token}"><input type=hidden name=job_id value="{job_id}">'
    questions = ""
    if missing:
        questions = (f'<div class="card needs"><h2>Answer {len(missing)} question(s) first</h2>'
                     f'<form method=post action="/edit-all">{hidden}<table class=compact>'
                     + "".join(f'<tr><td>{esc(shown(a))}{" *" if a["required"] else ""}'
                               + (f'<div class=muted>{esc(a["note"])}</div>' if a.get("note") else "") + '</td>'
                               f'<td>{answer_input(a, True)}</td></tr>' for a in missing)
                     + '</table><button class=primary>Save answers</button></form></div>')
    frames = "".join(
        f'<div class="card doc"><div class=row style="justify-content:space-between"><h2 style="margin:0">'
        f'{"Resume" if kind == "resume" else "Cover letter"}</h2><a target=_blank href="/file?path={esc(d["pdf"])}">'
        f'open full size ↗</a></div><iframe src="/file?path={esc(d["pdf"])}#view=FitH" title="{kind}"></iframe></div>'
        for kind, d in docs.items() if d and d.get("pdf"))
    listed = [a for a in packet["answers"] if a.get("kind") != "file" and not answers.is_cover_letter(a)]
    answer_rows = "".join(f'<tr><td>{esc(shown(a))}{" *" if a["required"] else ""}</td><td>{answer_input(a, True)}</td></tr>'
                          for a in listed)
    when = (profile.get("preferences") or {}).get("people_when", "prepared")
    contacts = (people_card(app, job, packet) if (packet.get("people") or {}).get("people") or when != "approved" else
                '<div class=card id=people><h2>People to contact</h2><p class=muted>Found after you submit: each '
                'with a LinkedIn note and an email written for them, ready to copy or open in Gmail.</p></div>')
    if job["status"] in ("approved", "submitting"):
        decide = f'<span class=muted>Submitting: watch Job Agent\'s Chrome window. This page updates.</span>'
    elif missing:
        decide = f'<button class=primary disabled>Submit application</button><span class=muted>Answer the {len(missing)} question(s) above first.</span>'
    elif auto:
        decide = (form(app, "/send", "Submit application", {"job_id": job_id}, True)
                  + '<span class=muted>Sends exactly this resume, letter and these answers.</span>')
    else:
        decide = f'<a class="button primary" href="/job/{job_id}/apply">Apply yourself: copy and paste →</a>'
    bar = (f'<div class="actionbar decide">{decide}'
           f'<details class=changes><summary>Request changes</summary><form method=post action="/revise">{hidden}'
           '<textarea name=note rows=3 required placeholder="e.g. Lead with the YOLO project, make the letter shorter, '
           'mention NYC."></textarea><button class=primary>Make these changes</button> <span class=muted>Claude '
           'redoes the resume, letter and answers with your note; you review it again.</span></form></details>'
           + (f'<a class=button href="/job/{job_id}/apply">Apply yourself</a>' if auto else "")
           + form(app, "/reject", "Don't apply", {"job_id": job_id}) + '</div>')
    body = f"""<p class=muted><a href="/queue">← To review</a></p>
    <h1>{esc(job["title"])}</h1>
    <p class=muted>{esc(job["company"])} · {esc(job["location"] or "")}{f" · <b>{esc(pay)}</b>" if pay else ""} ·
    <a href="{esc(job["url"])}" target=_blank rel=noopener>the posting ↗</a></p>
    <div class="outcome {tone}">{said}</div>
    <div class=row style="gap:8px;margin-bottom:14px;justify-content:flex-start">{chips}</div>
    {questions}
    <div class=docs>{frames or '<div class=card>No documents yet.</div>'}</div>
    <details class=card><summary><b>All {len(listed)} answers that will be sent</b> <span class=muted>· edit any, then Save</span></summary>
    <form method=post action="/edit-all">{hidden}<table class=compact>{answer_rows}</table><button>Save changes</button></form></details>
    {contacts}
    {bar}<script src="/copy.js"></script>"""
    return layout(app, "/queue", body, flash, title=f"{job['title']} at {job['company']}")


def page_job(app: Dashboard, job_id: int, flash: str) -> bytes:
    job = app.tracker.get(job_id)
    if job is None:
        return layout(app, "/queue", "<h1>No such job</h1>")
    packet = packets.load(job)
    where = " · ".join(esc(part) for part in (job["company"], job["location"]) if part)
    pay = pay_tag(job, long=True)
    head = (f'<h1>{esc(job["title"])}</h1><p class=muted>{where} · {pay}'
            f'<a href="{esc(job["url"])}" target=_blank rel=noopener>open the posting ↗</a> · '
            f'{pill(job["status"])} '
            # Said in full below for jobs that weren't prepared.
            f'{"" if packet is None and job["status"] in NOT_PREPARED else esc(job["reason"] or "")}</p>')
    if packet is None:
        details = json.loads(job["details"] or "{}")
        fit = details.get("fit")
        preparing = job["status"] == "preparing" or any(
            t["kind"] in PREPARES and t["job_id"] == job_id and t["status"] in ("queued", "running", "stopping")
            for t in app.tracker.tasks(30))
        note = ""
        if preparing:
            note = progress_card(app, job_id)
        elif job["status"] == "found":
            note = (f'<div class=row style="margin:0 0 14px">{prepare_button(app, job, True)}<span class=muted>Not '
                    'prepared yet: reads the posting, checks your fit, then writes the application.</span></div>')
        elif job["status"] == "needs_you":  # Stopped on a question you didn't answer in time.
            note = (f'<div class=row style="margin:0 0 14px">{prepare_button(app, job, True)}<span class=muted>Prepare '
                    'again when you can answer. Today\'s fit check is reused, so it goes straight to the form.</span></div>')
        elif job["status"] in ("rejected", "skipped"):
            note = form(app, "/requeue", "Move back to New", {"job_id": job_id}) + " "
        mark = (form(app, "/mark-applied", "I applied to this myself", {"job_id": job_id})
                if job["status"] in ("found", "filtered_out", "closed", "skipped", "failed", "rejected") else "")
        advice = strategy.Advisor(app.tracker, app.settings).advise(job)
        tone, said = what_happened(app, job)
        return layout(app, "/applications" if job["status"] == "submitted" else "/jobs",
                      head + f'<div class="outcome {tone}"><b>What happened:</b> {said}</div>' + note + ("" if preparing else not_prepared_card(app, job)) + route_card(advice)
                      + application_block(app, job) + (fit_card(fit, flags=True) if fit else "")
                      + description_card(job) + mark,
                      flash, refresh=preparing, title=f"{job['title']} at {job['company']}")
    editable = job["status"] in ("prepared", "approved", "needs_you")
    fit = packet["fit"]
    problems = packets.missing(packet)
    checks = packet["checks"]
    warn = []
    shown = labeler(packet["answers"], config.load_profile())
    needs = (f'<div class="flash warn"><b>{len(problems)} question(s) need your answer</b>'
             f'<ul style="margin:6px 0 0;padding-left:20px">'
             + "".join(f'<li><a href="#a-{esc(a["key"])}">{esc(shown(a))}</a></li>' for a in problems)
             + "</ul>" + ('<p style="margin:8px 0 0">Your work authorization isn\'t set: choose it once on the '
                          '<a href="/profile#authorization">Profile page</a> and these questions are answered in '
                          'code on applications prepared from then on.</p>'
                          if any("work_authorization" in (a.get("note") or "") for a in problems) else "")
             + "</div>") if problems else ""
    warn += [esc(c) for c in packets.consistency(packet, config.load_profile())]
    prefs = config.for_job(config.load_profile(), job).get("preferences") or {}
    if checks.get("resume_pages", 1) > int(prefs.get("resume_pages") or 1):
        warn.append(f"The resume is {checks['resume_pages']} pages, more than the {prefs.get('resume_pages') or 1} chosen.")
    own = json.loads(job["details"] or "{}").get("settings")
    if own:  # Set from the chat for this job; every other job follows the Search page.
        from .prepare import LETTER_MODES

        warn.append("This job has its own settings: " + "; ".join(
            f"a {v}-page resume" if k == "resume_pages" else f"cover letters {LETTER_MODES[v]}"
            for k, v in own.items()) + ". The Search page's apply to every other job.")
    if checks.get("invented_numbers"):
        warn.append(f"Tailoring invented {esc(checks['invented_numbers'])}; your resume was used unchanged.")
    warn += [esc(n) for n in packet.get("form_notes", [])]
    docs = "".join(f'<a class=button target=_blank href="/file?path={esc(d["pdf"])}">{k.replace("_", " ")} PDF</a> '
                   for k, d in packet["documents"].items() if d)
    rows = answer_groups(packet["answers"], shown, editable)
    answers_card = (f'<form method=post action="/edit-all" class=card><input type=hidden name=token value="{app.token}">'
                    f'<input type=hidden name=job_id value="{job_id}"><h2>Answers</h2>{rows}'
                    '<div class=save><button class=primary>Save changes</button>'
                    '<span class=muted>Only answers you changed are saved.</span></div></form>'
                    if editable else f'<div class=card><h2>Answers</h2>{rows}</div>')
    tail = packet.get("submission")
    researched = recorded = proof = ""
    if packet.get("research"):  # Company facts the letter and "why us" answers could use.
        facts = "".join(f'<li>{esc(f["fact"])} <span class=muted>“{esc(f["quote"][:160])}”</span> '
                        f'<a href="{esc(f["url"])}" target=_blank rel=noopener>source</a></li>'
                        for f in packet["research"]["facts"])
        researched = (f'<div class=card><b>Company research</b><p class=muted>{esc(packet["research"]["summary"])} '
                  f'<a href="/runs/research-{job_id}">How it searched</a></p>'
                  f'<ul>{facts or "<li class=muted>No verified facts; the letter sticks to the posting.</li>"}</ul></div>')
    if packet.get("recording"):  # Filled by the explore agent; submit replays these steps.
        from . import web

        review = Path(packet["_dir"]) / "review.png"
        shot = f' · <a target=_blank href="/file?path={esc(review)}">the form before submit</a>' if review.exists() else ""
        steps = "".join(f"<li>{esc(line)}</li>" for line in web.summary(packet["recording"]))
        recorded = (f'<div class=card><b>Filled by the browser agent</b><p class=muted>On submit, code replays '
                  f'these steps with your approved answers; nothing else is clicked. '
                  f'<a href="/runs/explore-{job_id}">How it got there</a>{shot}</p>'
                  f'<details><summary>{len(packet["recording"]["steps"])} recorded steps</summary><ol>{steps}</ol></details></div>')
    if tail:
        shot = f' <a target=_blank href="/file?path={esc(tail["screenshot"])}">screenshot</a>' if tail.get("screenshot") else ""
        proof = f'<div class=card><b>Submission</b><p>{esc(tail["result"].get("detail"))}{shot}</p></div>'
    buttons = []
    if job["status"] in ("prepared", "approved", "needs_you"):
        buttons.append(quiet(form(app, "/reject", "Don't apply", {"job_id": job_id}))
                       .replace("<button", '<button title="Drop this application: nothing is sent, and it moves to Dropped"', 1))
    letter = next((a for a in packet["answers"] if answers.is_cover_letter(a)), None)
    if letter and not packet["documents"].get("cover_letter") and job["status"] in ("prepared", "approved", "needs_you"):
        buttons.append(form(app, "/letter", "Write a cover letter", {"job_id": job_id}))
    if job["status"] == "needs_you":
        for outcome, label in (("submitted", "It went through"), ("prepared", "Back to queue"),
                               ("failed", "Mark failed")):
            buttons.append(form(app, "/resolve", label, {"job_id": job_id, "outcome": outcome}))
    if job["status"] in ("prepared", "approved", "needs_you", "rejected"):  # Applied outside the app.
        if packet:
            buttons.append(f'<a class="button" href="/job/{job_id}/apply">Apply yourself (copy and paste)</a>')
        buttons.append(form(app, "/mark-applied", "I applied to this myself", {"job_id": job_id}))
    if trace.runs(job_id):
        docs = f'<a class=button href="/job/{job_id}/trace">How this was made</a> ' + docs
    t = packet["tailoring"]
    advice = strategy.Advisor(app.tracker, app.settings).advise(job, packet)
    tailoring = (f'<div class=card><details><summary><b>How the resume was tailored</b> <span class=muted>(what '
                 f'matched, what was moved up, gaps: {len(t["gaps"])})</span></summary>'
                 f'<p><b>Matched:</b> {esc(joined(t["matched"]))}</p>'
                 f'<p><b>Emphasized:</b> {esc(joined(t["emphasized"]))}</p>'
                 f'<p><b>Gaps:</b> {esc(joined(t["gaps"]))}</p></details></div>')
    listed = [p for p in (packet.get("people") or {}).get("people", []) if not p.get("removed")]
    panels = [
        ("review", "Review", route_card(advice) + first_read_card(app, job, packet)),
        ("application", "Application" + (f" · {len(problems)} need you" if problems else ""),
         answers_card + ats_card(packet.get("ats")) + tailoring + recorded),
        ("fit", "Fit and research", fit_card(fit, flags=True) + researched + description_card(job, packet)),
        ("people", "People" + (f" · {len(listed)}" if listed else ""), people_card(app, job, packet)),
    ]
    tone, said = what_happened(app, job, packet)
    body = f"""{head}<div class="outcome {tone}"><b>What happened:</b> {said}</div>{first_review_note(app, job)}
    {"".join(f'<div class="flash bad">{w}</div>' for w in warn)}{needs}
    {decision_bar(job, packet, advice, len(warn), len(problems))}
    {next_step(app, job, packet, problems, warn)}
    <div class="row" style="margin-bottom:16px">{" ".join(buttons)} {docs}</div>
    {proof}
    {application_block(app, job)}
    {tabbed(panels, "application" if problems else "review")}"""
    working = any(t["job_id"] == job_id and t["kind"] in ("first_read", "people") and t["status"] in ("queued", "running")
                  for t in app.tracker.tasks(30))
    return layout(app, "/queue", body, flash, title=f"{job['title']} at {job['company']}", refresh=working)


EMAIL_STATUS = {"published": "shown on a page", "yours": "you entered it",
                "guessed": "guessed from the company's email format: it may bounce, so send the LinkedIn note too"}


def people_card(app: Dashboard, job: dict, packet: dict) -> str:
    """People at the company, each with drafts you edit and send from your own email."""
    found = packet.get("people") or {}
    listed = [p for p in found.get("people", []) if not p.get("removed")]
    finding = any(t["kind"] == "people" and t["job_id"] == job["id"] and t["status"] in ("queued", "running")
                  for t in app.tracker.tasks(30))
    again = ('<span class=muted>Finding people…</span>' if finding else
             form(app, "/people/find", "Find people again" if found else "Find people to contact", {"job_id": job["id"]}))
    if not listed:
        summary = esc(found.get("summary") or "Not looked up for this job.")
        return (f'<div class=card id=people><h2>People to contact</h2><p class=muted>{summary} '
                f'<a href="/search">Choose who to find</a>.</p>{again}</div>')
    applied = job["status"] == "submitted"
    blocks = [person_block(app, job, p, applied) for p in listed]
    trail = (f' <a href="/runs/{people.trace_name(job["id"])}">How it searched</a>'
             if (config.DATA_DIR / "runs" / f"{people.trace_name(job['id'])}.jsonl").exists() else "")
    return (f'<div class=card id=people><h2>People to contact</h2><p class=muted>{esc(found.get("summary") or "")}'
            f'{trail}</p><p class=muted>Advice: one person at a time; if there\'s no reply in '
            f'{people.SECOND_PERSON_DAYS} days, try the next; follow up once after a week. LinkedIn notes you send '
            f'yourself (the app never uses LinkedIn).</p>{"".join(blocks)}<div class=row>{again}</div></div>'
            f'<script src="/people.js"></script>')


def person_block(app: Dashboard, job: dict, person: dict, applied: bool) -> str:
    job_id, pid = job["id"], person["id"]
    links = [f'<a href="{esc(person["source"])}" target=_blank rel=noopener>source</a>']
    if person.get("linkedin"):
        links.append(f'<a href="{esc(person["linkedin"])}" target=_blank rel=noopener>LinkedIn</a>')
    why = esc(person.get("why") or "")
    email = person.get("email")
    address = (f'<b>{esc(email)}</b> <span class=muted>({EMAIL_STATUS.get(person.get("email_status"), "")})</span>'
               if email else '<span class=muted>No email found: add one below, or use the LinkedIn note.</span>')
    if person["kind"] in ("recruiter", "hiring_manager") and not applied:
        timing = "Advisers suggest sending this after you've applied."
    elif person["kind"] in ("background", "peer") and not applied:
        timing = "Good to send before you apply: a referral helps most then."
    else:
        timing = ""
    hint = f'<p class=muted style="margin:4px 0">{timing}</p>' if timing and not person.get("sent_at") else ""
    if person.get("evidence", "search result") == "search result" and not person.get("sent_at"):
        hint += ('<p class=warn style="margin:4px 0;font-size:13px">Found from a LinkedIn search headline, which '
                 'can be months out of date: check their profile shows they still work there before sending.</p>')
    message = person.get("draft") or {}
    checks = "".join(f'<div class="flash warn">Check: {esc(c)}</div>' for c in person.get("checks") or [])
    state, buttons = "", []
    if person.get("replied_at"):
        state = f'<span class=sent>Replied {person["replied_at"][:10]}</span>'
    elif person.get("sent_at"):
        state = f'<span class=sent>Emailed {person["sent_at"][:10]}</span>'
        if person.get("followed_up_at"):
            state += f' <span class=sent>· followed up {person["followed_up_at"][:10]}</span>'
        buttons.append(form(app, "/people/state", "They replied", {"job_id": job_id, "person": pid, "state": "replied"}))
        if not person.get("followed_up_at") and message.get("follow_up"):
            buttons += send_buttons(app, job_id, pid, follow_up=True)
        buttons.append(form(app, "/people/unsend", "Undo: I didn't send it", {"job_id": job_id, "person": pid}))
    elif email and message:
        buttons += send_buttons(app, job_id, pid)
    if message.get("body") and not person.get("sent_at"):
        buttons.append(f'<button type=button class=copy data-v="{esc(message["body"])}">Copy email</button>')
    if message.get("linkedin_note") and not person.get("replied_at"):
        buttons.append(f'<button type=button data-copy="note-{esc(pid)}">Copy LinkedIn note</button>')
        if person.get("linkedin"):
            buttons.append(f'<a class=button href="{esc(person["linkedin"])}" target=_blank rel=noopener>Open LinkedIn</a>')
    if not person.get("sent_at"):
        buttons.append(form(app, "/people/state", "Remove (left, or not right)",
                            {"job_id": job_id, "person": pid, "state": "removed"}))
    draft = ""
    if message:
        disabled = " disabled" if person.get("sent_at") and person.get("followed_up_at") else ""
        draft = (f'<details{"" if person.get("sent_at") else " open"}><summary class=muted>Drafts</summary>'
                 f'<form method=post action="/people/edit" class=draft><input type=hidden name=token value="{app.token}">'
                 f'<input type=hidden name=job_id value="{job_id}"><input type=hidden name=person value="{esc(pid)}">'
                 f'<label>To</label><input type=email name=email value="{esc(email or "")}" placeholder="name@company.com">'
                 f'<label>Subject</label><input type=text name=subject value="{esc(message["subject"])}">'
                 f'<label>Email ({len(message["body"].split())} words)</label><textarea name=body rows=7>{esc(message["body"])}</textarea>'
                 f'<label>LinkedIn connection note ({len(message["linkedin_note"])}/{people.NOTE_CHARS} characters): '
                 f'copy it, open their profile, Connect, Add a note</label>'
                 f'<textarea class=short name=linkedin_note id="note-{esc(pid)}">{esc(message["linkedin_note"])}</textarea>'
                 f'<label>Follow-up (one week later, if there\'s no reply)</label>'
                 f'<textarea class=short name=follow_up>{esc(message["follow_up"])}</textarea>'
                 f'<div class=row><button{disabled}>Save drafts</button></div></form></details>')
    return (f'<div class=person><div class=row><b>{esc(person["name"])}</b>'
            f'<span class=pill>{esc(people.KINDS[person["kind"]])}</span><span class=muted>{esc(person["title"])}</span>'
            f'{state}</div><p class=muted style="margin:4px 0">{why} · {" · ".join(links)}</p>'
            f'<p style="margin:4px 0">{address}</p>'
            f'{hint}'
            f'{checks}{draft}<div class=row>{" ".join(buttons)}</div></div>')


def send_buttons(app: Dashboard, job_id: int, pid: str, follow_up: bool = False) -> list[str]:
    """Open the draft in Gmail or your mail app; it's recorded as sent (undo if you don't send it)."""
    label = "follow-up" if follow_up else "email"
    out = []
    for via, name, target in (("gmail", "Gmail", " target=_blank"), ("mail", "your mail app", "")):
        out.append(f'<form method=post action="/people/send" class=send style="display:inline"{target}>'
                   f'<input type=hidden name=token value="{app.token}"><input type=hidden name=job_id value="{job_id}">'
                   f'<input type=hidden name=person value="{esc(pid)}"><input type=hidden name=via value="{via}">'
                   f'<input type=hidden name=follow_up value="{1 if follow_up else ""}">'
                   f'<button class="{"primary" if via == "gmail" else ""}">Send {label} in {name}</button></form>')
    return out




def page_resumes(app: Dashboard, flash: str) -> bytes:
    versions = resumes.parsed()
    rows = []
    for v in versions:
        checks = v.get("checks", {})
        flags = [f"numbers not in the PDF: {', '.join(checks['invented_numbers'])}"] if checks.get("invented_numbers") else []
        if checks.get("unknown_words"):
            flags.append(f"words not in the PDF: {', '.join(checks['unknown_words'][:12])}")
        if checks.get("left_out"):
            flags.append(f"left out of the Markdown (add them back below): {', '.join(checks['left_out'][:12])}")
        rows.append(
            f'<tr><td><a target=_blank href="/file?path={esc(resumes.folder() / v["source"])}">{esc(v["source"])}</a>'
            f'<div class="muted src" style="white-space:pre-line">{esc(re.sub(r"[*`]+", "", v.get("notes") or ""))}</div>'
            f'{"".join(f"<div class=warn>{esc(f)}</div>" for f in flags)}</td>'
            f'<td>{esc(v["latest_date"] or "unknown")}</td>'
            f'<td>{form(app, "/resumes/remove", "Remove", {"stem": v["stem"]})}</td></tr>')
    proposal = resumes.proposal()
    review = ""
    if proposal:
        master = resumes.current_master() or ""
        diff = []
        for line in difflib.unified_diff(master.splitlines(), proposal["markdown"].splitlines(), lineterm="", n=2):
            if line.startswith(("---", "+++", "@@")):
                continue
            kind = "add" if line.startswith("+") else "del" if line.startswith("-") else ""
            diff.append(f'<div class="{kind}">{esc(line)}</div>')
        checks = proposal["checks"]
        warn = []
        if checks.get("invented_numbers"):
            warn.append(f"Numbers that are in none of your resumes: {', '.join(checks['invented_numbers'])}")
        if checks.get("unknown_words"):
            warn.append(f"Words that are in none of your resumes: {', '.join(checks['unknown_words'][:20])}")
        if checks.get("left_out"):
            warn.append(f"Words from your resume that the proposal left out: {', '.join(checks['left_out'][:20])}")
        possible = proposal.get("possible") or []
        possible_card = (
            '<div class="flash warn"><b>Possible repeats, both kept.</b> Each pair may be one accomplishment, '
            "but each wording says something the other doesn't (a number, a name). Keep one, or both, by "
            "editing below:<ul>" + "".join("<li>" + " <b>/</b> ".join(esc(t) for t in g["lines"]) + "</li>"
                                           for g in possible) + "</ul></div>") if possible else ""
        combined = proposal.get("combined") or []
        combined_card = (
            f"<details><summary>Repeats combined ({len(combined)}): the fuller wording kept</summary><ul>"
            + "".join(f"<li>{esc(' / '.join(c['kept']))}<div class=muted>left out: "
                      f"{esc(' / '.join(c['left_out']))}</div></li>" for c in combined) + "</ul></details>") if combined else ""
        review = f"""<div class=card><h2>Proposed master resume</h2>
        <p class=muted>Merged from, oldest first: {esc("; ".join(proposal["sources"]))}</p>
        {"".join(f'<div class="flash bad">{esc(w)}</div>' for w in warn)}
        <p><b>How it was merged:</b></p><ul>{"".join(f"<li>{esc(c)}</li>" for c in proposal["changes"])}</ul>
        {possible_card}
        <p><b>Kept from older versions</b> <span class=muted>(only an older version has these)</span>:</p>
        <ul>{"".join(f"<li>{esc(k['line'])} <span class=muted>({esc(k['from'])})</span></li>" for k in proposal.get("kept", [])) or "<li>None</li>"}</ul>
        {combined_card}
        <div class=row style="margin:12px 0">{form(app, "/resumes/accept", "Accept as master resume", primary=True)}
        {form(app, "/resumes/discard", "Discard")}</div>
        <details open><summary>Changes against your current master</summary>
        <pre class=diff>{"".join(diff) or "No differences."}</pre></details>
        <details><summary>Edit the proposed resume</summary>
        <form method=post action="/resumes/edit"><input type=hidden name=token value="{app.token}">
        <textarea name=markdown style="min-height:520px;font:12px/1.5 ui-monospace,monospace">{esc(proposal["markdown"])}</textarea>
        <div class=row style="margin-top:8px"><button>Save edits</button>
        <span class=muted>The truth checks run again on your edits.</span></div></form></details></div>"""
    master = resumes.current_master()
    body = f"""<h1>Resumes</h1>
    <div class=card><h2>Add resumes</h2>
    <p class=muted>Upload one or more resume PDFs. Each is read and turned into Markdown with its
    wording kept, then all are merged into one master resume: everything from every version, with
    the newest version winning where they disagree. You review the result before it replaces
    your master resume, and the old one is kept in profile/resume-history/.</p>
    {upload_form(app)}</div>
    <div class=card><h2>Your resumes <span class=muted>(oldest content first)</span></h2>
    <table><tr><th>File</th><th>Content through</th><th></th></tr>
    {"".join(rows) or '<tr><td colspan=3 class=muted>None yet.</td></tr>'}</table>
    {'<div class=row style="margin-top:12px">' + form(app, "/resumes/merge", "Merge again") + '</div>' if versions else ''}</div>
    {review}
    <div class=card><h2>Your master resume</h2>
    <p class=muted>{"Everything true you might ever include; each application gets a tailored cut of it. "
                    "Edit it any time: the previous version goes to profile/resume-history/, and your "
                    '<a href="/profile">profile</a> facts are updated from it.' if master else
                    "None yet. Upload your resume above and accept the proposal, or write it here in Markdown "
                    "(# Name, ## Sections, ### Roles, - bullets)."}</p>
    <form method=post action="/resumes/master"><input type=hidden name=token value="{app.token}">
    <textarea name=markdown style="min-height:520px;font:12.5px/1.55 ui-monospace,monospace"
    placeholder="# Your Name&#10;City · email · phone · links&#10;&#10;## Experience&#10;### Role — Company&#10;- What you did and its result">{esc(master or "")}</textarea>
    <div class=row style="margin-top:10px"><button class=primary>Save master resume</button></div></form></div>"""
    running = any(t["status"] in ("queued", "running") and t["kind"] in ("import_resume", "merge_resumes")
                  for t in app.tracker.tasks(10))
    return layout(app, "/resumes", body, flash, refresh=running)


def shown(path) -> str:
    """A path as you'd recognise it: relative to the app's folder when it's inside it."""
    return str(path.relative_to(config.HOME)) if path.is_relative_to(config.HOME) else path.name


PROFILE_SECTIONS = [
    ("profile.yaml", "Profile settings",
     "Preferences, standard answers (start date, how you heard about the job, salary), work authorization and "
     "voluntary demographic answers. Anything here also overrides a fact from your resume, e.g. "
     "<code>contact: {phone: \"+1 555 0100\"}</code>. The Search page's settings win over these preferences."),
    ("answers.yaml", "Saved answers",
     "Answers you ticked \"remember\" on, reused for the same question on later applications."),
    ("story-bank.md", "Story bank",
     "Real examples from your work, for essay questions (\"Tell us about a time…\"). Only these are used."),
    ("writing-sample.md", "Writing sample",
     "A few paragraphs you wrote, so cover letters sound like you."),
]


def page_profile(app: Dashboard, flash: str) -> bytes:
    """Everything about you, editable any time; facts from the resume shown as the base."""
    derived = config.PROFILE_DIR / "resume-profile.yaml"
    facts = (f'<div class=card><h2>From your resume</h2><p class=muted>Your name, contact details, links, education '
             f'and work authorization, read from your <a href="/resumes">master resume</a> each time it changes. '
             f'To change one, edit the resume, or override it in Profile settings below.</p>'
             f'<pre>{esc(derived.read_text(encoding="utf-8"))}</pre></div>') if derived.exists() else (
        '<div class=card><h2>From your resume</h2><p class=muted>Nothing yet: add your '
        '<a href="/resumes">master resume</a> and your details are read from it.</p></div>')
    auth = config.load_profile().get("work_authorization") or {}
    if "authorized_in_us" in auth:
        status = (f'<div class=card><h2>Work authorization</h2><p style="margin:0">{esc(auth.get("rule") or auth.get("status") or "From your profile")}: '
                  f'authorized in the U.S. {"yes" if auth["authorized_in_us"] else "no"}; sponsorship now '
                  f'{"yes" if auth.get("requires_sponsorship_now") else "no"}, later '
                  f'{"yes" if auth.get("requires_sponsorship_future") else "no"}.</p><p class=muted '
                  f'style="margin:6px 0 0">Forms\' authorization and sponsorship questions are answered from this, '
                  f'in code. Change it under work_authorization in Profile settings.</p></div>')
    else:
        options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in actions.AUTHORIZATION.items())
        status = (f'<div class="card" id=authorization><h2>Work authorization</h2><p class=muted>Not set, so every '
                  f'form\'s "authorized to work?" and "need sponsorship?" questions are left for you. Choose once '
                  f'and they\'re answered in code from fixed rules. Not listed? Add it in Profile settings.</p>'
                  f'<form method=post action="/profile/authorization" class=row><input type=hidden name=token '
                  f'value="{app.token}"><select name=choice required style="width:auto"><option value="" selected disabled>'
                  f'Choose your status…</option>{options}</select>'
                  f'<button class=primary>Save</button></form></div>')
    cards = []
    for name, title, help_text in PROFILE_SECTIONS:
        text = config.read_optional(name) or ""
        mono = config.EDITABLE[name] == "yaml"
        cards.append(
            f'<div class=card><h2>{title} <span class=muted style="font-weight:500">profile/{name}</span></h2>'
            f'<p class=muted>{help_text}</p><form method=post action="/profile/save">'
            f'<input type=hidden name=token value="{app.token}"><input type=hidden name=file value="{name}">'
            f'<textarea name=content style="min-height:{360 if mono else 200}px;'
            f'{"font:12.5px/1.55 ui-monospace,monospace" if mono else ""}">{esc(text)}</textarea>'
            f'<div class=row style="margin-top:10px"><button class=primary>Save</button></div></form></div>')
    body = f"""<h1>Profile</h1>
    <p class=muted style="margin-top:-8px">Stays on your computer; sent to Claude only to tailor resumes and answer
    application questions.</p>
    {status}{facts}{"".join(cards)}"""
    return layout(app, "/profile", body, flash)


OUTCOME_NAMES = {"applied": "applied, no answer yet", "oa": "online assessment", "interview": "interview",
                 "offer": "offer", "rejected": "rejected", "withdrawn": "withdrawn",
                 "no_response": "no response", "contacted": "emailed someone",
                 "followed_up": "followed up"}


def page_applications(app: Dashboard, show: str, flash: str) -> bytes:
    quiet = history.mark_quiet(app.tracker)
    if quiet:
        flash = (flash + " " if flash else "") + (f"{quiet} application(s) marked no response: no reply in "
                                                  f"{history.QUIET_DAYS} days.")
    stats = history.summary(app.tracker)
    lines = history.breakdown(app.tracker) if stats["total"] >= 5 else []
    table = "".join(f'<tr><td class=muted>{esc(r["group"]) if i == 0 or lines[i - 1]["group"] != r["group"] else ""}</td>'
                    f'<td>{esc(r["value"])}</td><td>{r["n"]}</td><td>{r["heard"]}%</td><td>{r["positive"]}%</td></tr>'
                    for i, r in enumerate(lines))
    rates = (f'<div class=card><h2>What gets answers</h2><table><tr><th></th><th></th><th>Applications</th>'
             f'<th>Heard back</th><th>Assessment, interview or offer</th></tr>{table}</table>'
             f'<p class=muted style="margin-top:8px">Small groups swing a lot: read these as hints, not proof.</p></div>'
             if lines else "")
    tiles = "".join(f'<a class="stat" href="/applications?outcome={o}" style="text-decoration:none;color:inherit">'
                    f'<b>{stats["counts"][o]}</b><span class=muted>{OUTCOME_NAMES[o]}</span></a>'
                    for o in OUTCOMES if stats["counts"][o] or o in ("applied", "interview", "offer"))
    rows = []
    for job in app.tracker.applications():
        outcome = job["outcome"] or "applied"
        if show and outcome != show:
            continue
        options = "".join(f'<option value="{o}"{" selected" if o == outcome else ""}>{OUTCOME_NAMES[o]}</option>'
                          for o in OUTCOMES)
        date = (job["submitted_at"] or "")[:10]
        unknown = "" if job["applied_date_known"] else ' <span class=warn title="Date unknown: imported without one">?</span>'
        rows.append(
            f'<tr><td style="white-space:nowrap">{date}{unknown}</td>'
            f'<td><a href="/job/{job["id"]}">{esc(job["company"])}</a><div class=muted>{esc(job["title"])}</div></td>'
            f'<td class=muted>{esc(job["applied_via"] or "")}</td>'
            f'<td><form method=post action="/outcome" class=row><input type=hidden name=token value="{app.token}">'
            f'<input type=hidden name=job_id value="{job["id"]}"><select name=outcome style="width:auto">{options}</select>'
            f'<input type=text name=note placeholder="note (optional)" style="width:160px">'
            f'<button>Save</button></form>'
            f'<div class=muted style="font-size:12px">since {(job["outcome_at"] or "")[:10]}</div></td></tr>')
    total = stats["total"]
    summary = (f'{total} application{"" if total == 1 else "s"} · {stats["response_rate"]}% heard back · '
               f'{stats["positive_rate"]}% reached an assessment, interview or offer.' if total else
               "No applications yet: submitted ones and ones you import appear here.")
    legend = ('<p class=muted style="margin-top:10px"><span class=warn>?</span> = date unknown (imported without '
              "one; counted from the import day for company caps). Set the real date on the job's page.</p>"
              if any("class=warn title=" in row for row in rows) else "")
    body = f"""<h1>Applications</h1>
    <div class=stats>{tiles}</div>
    <p class=muted>{summary}
    {'<a href="/applications">Show all</a>' if show else ''}</p>
    {rates}
    <div class=card><table><tr><th>Applied</th><th>Job</th><th>How</th><th>Outcome</th></tr>
    {"".join(rows) or '<tr><td colspan=4 class=muted>No applications yet. Each one you submit shows here, and '
     'you record what came of it (assessment, interview, offer) to see what works. Already applied to some jobs? '
     'Import your job sheet below, so they are never prepared again.</td></tr>'}
    </table>{legend}</div>
    <div class=card><h2>Import or export</h2>
    <p class=muted>Import a CSV job sheet with a link, company, role and a status column
    (Applied, OA, Interview, Offer, Rejected…). Rows matching jobs in your lists are marked applied, so
    the agent never prepares them. Importing again only adds what's new.</p>
    <form method=post action="/applications/import" enctype="multipart/form-data" class=row>
    <input type=hidden name=token value="{app.token}"><input type=file name=sheet accept=".csv,text/csv" required>
    <input type=text name=status_column placeholder="status column (optional)" style="width:200px">
    <button class=primary>Import</button></form>
    <p style="margin-top:12px"><a class=button href="/applications.csv">Export as CSV</a></p></div>"""
    return layout(app, "/applications", body, flash)


def application_block(app: Dashboard, job: dict) -> str:
    """Outcome and history on a job's page, once you've applied."""
    if job["status"] != "submitted":
        return ""
    events = "".join(f'<tr><td class=muted style="white-space:nowrap">{esc(e["at"][:10])}</td>'
                     f'<td>{esc(OUTCOME_NAMES.get(e["kind"], e["kind"]))}</td><td class=muted>{esc(e["note"] or "")}</td></tr>'
                     for e in app.tracker.events(job["id"]))
    date = (job["submitted_at"] or "")[:10]
    return (f'<div class=card><h2>Application</h2><p>Applied {date}'
            f'{" (date unknown)" if not job["applied_date_known"] else ""} · '
            f'{esc(OUTCOME_NAMES.get(job["outcome"] or "applied"))}</p>'
            f'<form method=post action="/applied-date" class=row><input type=hidden name=token value="{app.token}">'
            f'<input type=hidden name=job_id value="{job["id"]}"><input type=date name=date value="{date}" style="width:auto">'
            f'<button>Set applied date</button></form>'
            f'<table style="margin-top:10px"><tr><th>When</th><th>What</th><th>Note</th></tr>{events}</table></div>')


def seconds_text(value) -> str:
    value = float(value or 0)
    return f"{value:.1f} s" if value < 60 else f"{int(value // 60)} min {int(value % 60)} s"


def tokens_text(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def pretty_json(text: str) -> str:
    """JSON indented, with line breaks inside strings shown as line breaks (for reading, not parsing)."""
    try:
        return json.dumps(json.loads(text), indent=1, ensure_ascii=False).replace("\\n", "\n")
    except (ValueError, TypeError):
        return text


def node_state(node: dict) -> str:
    """ok, caught (a check stopped something) or stopped (an error ended it)."""
    if node.get("error"):
        return "stopped"
    flat = []

    def walk(n):
        for child in n["children"]:
            flat.append(child)
            walk(child)

    walk(node)
    return "caught" if any(c["type"] == "check" and not c["passed"] for c in flat) else "ok"


def timeline(nodes: list[dict]) -> str:
    """Steps with what happened inside each: model calls, agent runs, checks, notes."""
    out = []
    turns = [n for n in nodes if n["type"] == "model" and n.get("turn")]
    for node in nodes:
        kind = node["type"]
        if kind == "step":
            summary = node.get("error") or node.get("summary") or ""
            inside = f'<ul class=tl>{timeline(node["children"])}</ul>' if node["children"] else ""
            out.append(f'<li class="step" id="s{node["n"]}"><div class=head><b>{esc(node["name"])}</b>'
                       f'<span class="{"bad" if node.get("error") else "muted"}">{esc(summary)}</span>'
                       f'<span class=when>{seconds_text(node.get("seconds"))}</span></div>{inside}</li>')
        elif kind == "check":
            css, tag = ("pass", "✓ Check") if node["passed"] else ("caught", "⚑ Caught")
            out.append(f'<li><div class="ev {css}"><span class=tag>{tag}</span>{esc(node["name"])}'
                       f'{" — " + esc(node["detail"]) if node.get("detail") else ""}</div></li>')
        elif kind == "model" and not node.get("turn"):
            usage = node.get("usage") or {}
            name = MODEL_NAMES.get(node["model"], node["model"])
            line = (f'{esc(TASK_LABELS.get(node["task"], node["task"]))} · <b>{esc(name)}</b> · {esc(node["effort"])} '
                    f'effort · {seconds_text(node["seconds"])}'
                    + (f' · {tokens_text(usage.get("input", 0))} in / {tokens_text(usage.get("output", 0))} out'
                       if usage else ""))
            raw = (f'<div class=raw><details open><summary class=muted>Instructions (system prompt)</summary>'
                   f'<pre>{esc(node.get("system"))}</pre></details><details open><summary class=muted>What was sent'
                   f'</summary><pre>{esc(pretty_json(node.get("prompt", "")))}</pre></details><details open>'
                   f'<summary class=muted>What came back</summary><pre>{esc(pretty_json(node.get("reply") or node.get("error", "")))}'
                   f'</pre></details></div>')
            error = f' <span class=bad>{esc(node["error"][:200])}</span>' if node.get("error") else ""
            out.append(f'<li class=plain><div class="ev model{" err" if node.get("error") else ""}">'
                       f'<span class=tag>◆ Model</span>{line}{error}{raw}</div></li>')
        elif kind == "agent":
            used = turns
            spent = sum(t["seconds"] for t in used)
            model = MODEL_NAMES.get(used[0]["model"], used[0]["model"]) if used else ""
            out.append(f'<li class=plain><div class="ev model"><span class=tag>◆ Agent</span>{node["steps"]} turns'
                       f'{f" with {esc(model)}" if model else ""}{f" · {seconds_text(spent)}" if used else ""} · '
                       f'<a href="/runs/{esc(node["name"])}?from={node["start"]}">every turn, tool call and result</a>'
                       f'<div class=muted style="margin-top:4px">Report: {esc(node["report"][:600])}</div></div></li>')
        elif kind == "note":
            out.append(f'<li class=plain><div class=ev><span class=tag>•</span>{esc(node["text"])}</div></li>')
    return "".join(out)


def page_trace(app: Dashboard, job_id: int, run_id: str) -> bytes:
    """How a job's packet (or a later run on it) was made, step by step."""
    job = app.tracker.get(job_id)
    paths = trace.runs(job_id)
    if job is None or not paths:
        return layout(app, "/queue", "<h1>No runs recorded for this job yet</h1>")
    path = next((p for p in paths if p.stem == run_id), paths[0])
    shown = trace.tree(trace.read(path))
    run, end, totals = shown["run"], shown["end"], shown["totals"]
    tabs = "".join(f'<a class="tab{" on" if p == path else ""}" href="/job/{job_id}/trace?run={p.stem}">'
                   f'{esc(trace.KINDS.get(p.stem.split("-", 2)[2], p.stem))} · {p.stem[4:6]}/{p.stem[6:8]} '
                   f'{p.stem[9:11]}:{p.stem[11:13]}</a>' for p in paths)
    steps = [n for n in shown["root"]["children"] if n["type"] == "step"]
    strip = "".join(f'<a class="{node_state(n)}" href="#s{n["n"]}">{esc(n["name"])}'
                    f'<span>{seconds_text(n.get("seconds"))}</span></a>' for n in steps)
    status = say(end.get("status") or "running") + ("…" if not end.get("status") else "")
    cost = (f'<div><b>${totals["cost"]:.2f}</b><span>'
            f'{"API price equivalent (your Claude plan pays)" if totals.get("plan") else "model cost"}'
            f'</span></div>') if totals["cost"] else ""
    live = not end
    body = f"""<h1>How this was made</h1>
    <p class=muted><a href="/job/{job_id}">{esc(job["title"])} at {esc(job["company"])}</a> ·
    {esc(trace.KINDS.get(run.get("kind"), run.get("kind", "")))} · {esc(status)}
    {("· " + esc(end.get("detail"))) if end.get("detail") else ""} · {seconds_text(end.get("seconds"))} in all</p>
    <div class=tabs>{tabs}</div>
    <div class=totals><div><b>{len(steps)}</b><span>steps</span></div>
    <div><b>{totals["calls"]}</b><span>model requests{f" + {totals['turns']} agent turns" if totals["turns"] else ""}</span></div>
    <div><b>{tokens_text(totals["input"])} / {tokens_text(totals["output"])}</b><span>tokens in / out</span></div>{cost}
    <div><b>{totals["passed"]} · {totals["caught"]}</b><span>checks passed · caught something</span></div></div>
    <div class=strip>{strip}</div>
    <div class=card><div class=row style="margin-bottom:12px">
    <label class=row style="gap:6px"><input type=checkbox id=show-raw> Show prompts and replies</label>
    <label class=row style="gap:6px"><input type=checkbox id=only-checks> Only the checks</label>
    <span class=muted>Checks are rules in code, not the model: ✓ passed, ⚑ caught something and acted on it.</span></div>
    <ul class=tl id=timeline>{timeline(shown["root"]["children"])}</ul></div>
    <script src="/trace.js"></script>"""
    return layout(app, "/queue", body, refresh=live, title=f"How it was made: {job['title']}")


HOW_MD = STATIC / "how-it-works.md"
# The journey of one application: (stage, who does it, what happens, where in the code).
JOURNEY = [
    ("Find", "code", "Job lists and company boards, read in a few minutes; Discover searches job sites for companies "
     "you haven't heard of", "sources.py, discover.py"),
    ("Rank", "code + model", "Free keyword scores for every job, then Haiku scores the best 120 against your words",
     "matching.py"),
    ("Filter", "code", "Location, season, degree, seniority, sponsorship, company and daily limits", "filters.py, companies.py"),
    ("Read", "code", "The posting rendered in a browser; only text a person can see is kept", "prepare.py, browser.py"),
    ("Fit", "model", "Opus checks every requirement against your resume and scores the fit", "prepare.py"),
    ("Form", "code", "The application's questions, read from Greenhouse, Lever, Ashby or Workday", "greenhouse.py, …"),
    ("Answers", "code + model", "Profile and saved answers in code; Opus drafts the rest from your material",
     "answers.py"),
    ("Resume", "model + code", "Opus tailors it; code rejects invented numbers and fits it to the page", "prepare.py, latex.py"),
    ("Research", "agent", "Searches and reads company pages; keeps facts quoted from them", "research.py"),
    ("People", "agent + model", "Finds people to contact; Opus drafts a short email and LinkedIn note", "people.py"),
    ("Approve", "you", "You review everything; approval records a fingerprint of it", "actions.py"),
    ("Submit", "code", "Checks nothing changed, types your approved answers, saves a screenshot", "submit.py"),
]


def page_how(app: Dashboard) -> bytes:
    import markdown

    stages = "".join(f'<a class="who-{who.split()[0]}" title="{esc(what)}">'
                     f'{esc(stage)}<span>{esc(who)}</span></a>' for stage, who, what, _ in JOURNEY)
    rows = "".join(f'<tr><td><b>{esc(stage)}</b></td><td><span class=pill>{esc(who)}</span></td><td>{esc(what)}</td>'
                   f'<td class=muted><code>{esc(where)}</code></td></tr>' for stage, who, what, where in JOURNEY)
    example = next((int(p.parent.name) for p in trace.recent(1)), None)
    link = (f' <a href="/job/{example}/trace">See a real one, step by step.</a>' if example else "")
    text = markdown.markdown(HOW_MD.read_text(encoding="utf-8"), extensions=["tables"])
    body = f"""<h1>How it works</h1>
    <div class=card><h2>The journey of one application</h2>
    <p class=muted>Who does each step: <b>code</b> (fixed rules), a <b>model</b> (one request), an <b>agent</b> (a model
    choosing its own steps with tools), or <b>you</b>.{link}</p>
    <div class=strip>{stages}</div>
    <table><tr><th>Step</th><th>Who</th><th>What happens</th><th>Code</th></tr>{rows}</table>
    <p class=muted>The <a href="/assistant">assistant</a> uses the same steps as tools, so a chat request follows the
    same path and the same checks.</p></div>
    <div class="card md">{text}</div>"""
    return layout(app, "/how", body)




def page_run(app: Dashboard, name: str, start: int = 0) -> bytes:
    """How an exploration, research or people-finding agent worked on a job, step by step."""
    from .harness import read_trace, trace_path

    kind, job_id = name.split("-")
    job = app.tracker.get(int(job_id))
    entries = read_trace(trace_path(name))[start:]
    doing = {"explore": "Fill in the application", "research": "Research the company",
             "people": "Find people to contact"}[kind]
    goal = f"{doing} for {job['title']} at {job['company']}" if job else ""
    rows = []
    for entry in entries:
        kind, data = entry["kind"], entry["data"]
        if kind == "thought":
            rows.append(f'<div class=card style="margin:0 0 8px">{esc(data)}</div>')
        elif kind == "call":
            args = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)[:120]}" for k, v in data["args"].items())
            rows.append(f'<div style="margin:0 0 4px"><b>→ {esc(data["name"])}</b>'
                        f'<span class=muted>({esc(args)})</span></div>')
        elif kind == "result":
            ok = data.get("ok")
            body = data.get("result") if ok else data.get("error")
            text = json.dumps(body, ensure_ascii=False, indent=1) if not isinstance(body, str) else body
            rows.append(f'<details style="margin:0 0 10px 18px"><summary class="{"muted" if ok else "bad"}">'
                        f'{"result" if ok else "error"}: {esc(text[:140])}</summary><pre>{esc(text[:6000])}</pre></details>')
        elif kind == "finish":
            rows.append(f'<div class=card><h2>Report</h2>{esc(data)}</div>')
    back = f' · <a href="/job/{job_id}/trace">back to how this was made</a>' if job else ""
    body = (f'<h1>{esc(doing)}</h1><p class=muted>{esc(goal)}{back}</p>'
            + ("".join(rows) or "<p class=muted>No steps recorded.</p>"))
    return layout(app, "/", body)


SUGGESTIONS = [
    "Find my 5 best matches, one per company, and prepare them.",
    "What's waiting for me, and what should I look at first?",
    "Add my new project to my resume.",
    "Look up what this company works on before I apply.",
]


def page_assistant(app: Dashboard, chat_id: int | None, draft: str = "") -> bytes:
    chat = app.chats.chat(chat_id) if chat_id else None
    model = chat["model"] if chat else app.turns.default_model()
    names = {**{m: MODEL_NAMES.get(m, m) for m in llm_models.TIERS.values()}, model: MODEL_NAMES.get(model, model)}
    options = "".join(f'<option value="{esc(m)}"{" selected" if m == model else ""}>{esc(n)}</option>'
                      for m, n in names.items())
    from .chat import EFFORTS, effort_for

    effort = effort_for(chat) if chat else app.turns.default_effort()
    efforts = "".join(f'<option value="{k}"{" selected" if k == effort else ""}>{v}</option>'
                      for k, v in EFFORTS.items())
    chats = "".join(f'<a class="c{" on" if chat and c["id"] == chat["id"] else ""}" href="/assistant?chat={c["id"]}">'
                    f'<span>{esc(c["title"])}</span><button data-delete="{c["id"]}" title="Delete chat">×</button></a>'
                    for c in app.chats.chats())
    hello = "" if chat else (
        '<div id=empty><h1>What can I do for you?</h1><p class=muted>I can do anything this app does: find and '
        'prepare applications, fix a packet, edit your resume, profile or search, and look things up on the web. '
        'You confirm every submission.</p><div class=prompts>'
        + "".join(f'<button data-prompt="{esc(t)}">{esc(t)}</button>' for t in SUGGESTIONS) + "</div></div>")
    body = f"""<div class=chat id=chat data-token="{app.token}" data-chat="{chat["id"] if chat else ""}">
    <nav class=chats><a class="button new" href="/assistant?new=1">+ New chat</a>{chats}</nav>
    <section class=convo><div id=tasks></div>{hello}<div id=log><div id=live></div></div>
    <div class=composer><div class=box><textarea id=message rows=1 placeholder="Message the assistant">{esc(draft)}</textarea>
    <div class=row><span><select id=model title="Model for this chat">{options}</select>
    <select id=effort title="How hard it thinks: higher is slower and uses more of your plan">{efforts}</select></span>
    <span><button id=stop hidden>Stop</button> <button id=send class=primary>Send</button></span></div></div></div>
    </section></div><script src="/assistant/chat.js"></script>"""
    return layout(app, "/assistant", body)


def chat_poll(app: Dashboard, chat_id: int | None, since: int) -> dict:
    items = app.chats.items(chat_id, since) if chat_id else []
    rev = max([since] + [i["rev"] for i in items])
    active = [t for t in app.tracker.tasks(30) if t["status"] in ("queued", "running", "waiting")]
    from .assistant import task_brief

    partial = app.turns.partial(chat_id) if chat_id else None
    return {"rev": rev, "items": [{"id": i["id"], "kind": i["kind"], "data": public(i)} for i in items],
            "running": partial is not None, "partial": partial or "", "tasks": [task_brief(t) for t in active]}


def public(item: dict) -> dict:
    """An item as the page sees it (an undo card's saved text stays on the server)."""
    return {k: v for k, v in item["data"].items() if k != "before"}


def chat_card(app: Dashboard, item_id: int, choice: str) -> None:
    """Your click on a card: confirm or cancel a submission, or undo an edit."""
    item = app.chats.item(item_id)
    if item is None or item["data"].get("state") != "pending":
        raise ValueError("That's already been handled.")
    data, chat_id = item["data"], item["chat_id"]
    if item["kind"] == "confirm" and choice == "yes":
        ids = [j["id"] for j in data["jobs"]]
        ready, problems = actions.ready_to_submit(app.tracker, app.settings, ids)
        if ready:
            app.ensure_worker()
        tasks = [app.tracker.add_task("submit", job_id) for job_id in ready]
        result = (f"Submitting {len(ready)}: watch the Chrome window." if ready else "Nothing was submitted.") + (
            " " + " ".join(problems) if problems else "")
        app.chats.change(item_id, state="done", result=result)
        app.chats.add(chat_id, "note", {"text": f"The user confirmed. Submit tasks {tasks} for jobs {ready}."
                                        + (f" Not submitted: {' '.join(problems)}" if problems else ""),
                                        "shown": f"You confirmed. {result}", "delivered": False})
    elif item["kind"] == "confirm" and choice == "no":
        app.chats.change(item_id, state="cancelled", result="Not submitted.")
        app.chats.add(chat_id, "note", {"text": f"The user chose not to submit jobs {[j['id'] for j in data['jobs']]} "
                                        "for now.", "shown": "You chose not to submit for now.", "delivered": False})
    elif item["kind"] == "outreach" and choice in ("sent", "no"):
        follow_up = data.get("follow_up")
        if choice == "sent":
            try:
                people.mark_sent(app.tracker, data["job_id"], data["person"], follow_up=bool(follow_up))
                result, note = "Opened in your email.", (f"The user opened the {'follow-up' if follow_up else 'email'} "
                                                         f"to {data['name']} in their email to send.")
            except ValueError as error:
                result, note = str(error), f"Not recorded as sent: {error}"
        else:
            result, note = "Not sent.", f"The user chose not to email {data['name']} for now."
        app.chats.change(item_id, state="done" if choice == "sent" else "cancelled", result=result)
        app.chats.add(chat_id, "note", {"text": note, "shown": result if choice == "no" else
                                        f"You opened the email to {data['name']}.", "delivered": False})
    elif item["kind"] == "undo" and choice == "undo":
        if data["file"] == "resume.md":
            resumes.save_master(data["before"])
            app.ensure_worker()
            app.tracker.add_task("sync_profile")
        else:
            actions.save_profile(app.tracker, data["file"], data["before"])
        app.chats.change(item_id, state="undone")
        app.chats.add(chat_id, "note", {"text": f"The user undid your edit to {data['file']}.",
                                        "shown": f"You undid the edit to {data['file']}.", "delivered": False})
    else:
        raise ValueError("Unknown choice.")


def page_activity(app: Dashboard) -> bytes:
    """Recent runs on jobs (each opens its timeline), then the worker's raw log."""
    text = LOG_PATH.read_text(encoding="utf-8")[-20000:] if LOG_PATH.exists() else (
        "No activity yet. Everything Job Agent does in the background is written here as it happens: useful "
        "when something fails and you want to see why.")
    running = app.worker is not None and app.worker.poll() is None
    rows = []
    for path in trace.recent(40):
        job_id = int(path.parent.name)
        job = app.tracker.get(job_id)
        shown = trace.tree(trace.read(path))
        end, totals = shown["end"], shown["totals"]
        status = say(end.get("status") or "running")
        rows.append(f'<tr><td class=muted style="white-space:nowrap">{path.stem[4:6]}/{path.stem[6:8]} '
                    f'{path.stem[9:11]}:{path.stem[11:13]}</td>'
                    f'<td><a href="/job/{job_id}/trace?run={path.stem}">{esc(trace.KINDS.get(shown["run"].get("kind"), ""))}'
                    f'</a></td><td>{esc(job["title"] if job else job_id)}<div class=src>{esc(job["company"] if job else "")}'
                    f'</div></td><td><span class="pill {esc(end.get("status") or "running")}">{esc(status)}</span></td>'
                    f'<td class=muted>{seconds_text(end.get("seconds"))}</td>'
                    f'<td class=muted>{totals["calls"]} model · {totals["passed"]} ✓ · {totals["caught"]} ⚑</td></tr>')
    runs = (f'<div class=card><h2>Recent runs</h2><p class=muted>Every run on a job, step by step: open one to see '
            f'what the model was asked, what it answered and what the checks in code decided.</p>'
            f'<table><tr><th>When</th><th>Run</th><th>Job</th><th>Result</th><th>Took</th><th>Inside</th></tr>'
            f'{"".join(rows)}</table></div>') if rows else ""
    body = (f'<h1>Activity</h1>{runs}<div class=card><details{" open" if not rows else ""}><summary><b>Worker log</b> '
            f'<span class=muted>(worker {"running" if running else "not running"}; full logs in data/logs/)</span>'
            f'</summary><pre>{esc(text)}</pre></details></div>')
    return layout(app, "/activity", body, refresh=running)


# ----- requests -------------------------------------------------------------

def handler_for(app: Dashboard):
    allowed_hosts = {f"127.0.0.1:{app.port}", f"localhost:{app.port}"}
    origin = f"http://127.0.0.1:{app.port}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, body: bytes, status: int = 200, ctype: str = "text/html; charset=utf-8",
                 headers: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def host_ok(self) -> bool:
            return self.headers.get("Host", "") in allowed_hosts

        def do_GET(self):
            self.safely(self.get)

        def do_POST(self):
            self.safely(self.post)

        def safely(self, handle):
            """A failing page shows its error instead of never answering (SystemExit included)."""
            try:
                handle()
            except (Exception, SystemExit) as error:  # noqa: BLE001 - shown to you, and logged.
                import traceback

                traceback.print_exc()
                try:
                    self.send(layout(app, "/", f'<h1>Something went wrong</h1><div class="flash bad">'
                                     f'{esc(type(error).__name__)}: {esc(error)}</div><p><a href="/">Back to '
                                     f'Today</a></p>'), 500)
                except Exception:  # noqa: BLE001 - the response may have started already.
                    pass

        def get(self):
            url = urlsplit(self.path)
            if url.path == "/healthz":
                return self.send(b"ok", ctype="text/plain")
            if not self.host_ok():
                return self.send(b"Forbidden", 403, "text/plain")
            if url.path in ASSETS:
                name = ASSETS[url.path]
                kind = "text/css" if name.endswith(".css") else "text/javascript"
                return self.send((STATIC / name).read_bytes(), ctype=f"{kind}; charset=utf-8")
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            flash = query.get("msg", "")
            parts = url.path.strip("/").split("/")
            if url.path == "/":
                return self.send(page_setup(app, flash) if setup_open(app) else page_today(app, flash))
            if url.path == "/setup":
                return self.send(page_setup(app, flash))
            if url.path == "/assistant":
                chat = query.get("chat", "")
                latest = app.chats.chats()
                if not chat.isdigit() and "new" not in query and "q" not in query and latest:
                    # The Assistant tab goes back to your latest chat; "+ New chat" starts one.
                    return self.send(b"", 303, headers={"Location": f"/assistant?chat={latest[0]['id']}"})
                return self.send(page_assistant(app, int(chat) if chat.isdigit() else None, query.get("q", "")))
            if url.path == "/tray":
                return self.send(tray(app).encode())
            if url.path == "/assistant/api/poll":
                chat, since = query.get("chat", ""), query.get("since", "0")
                state = chat_poll(app, int(chat) if chat.isdigit() else None, int(since) if since.isdigit() else 0)
                return self.send(json.dumps(state, default=str).encode(), ctype="application/json")
            if url.path == "/status":
                return self.send(page_status(app, flash))
            if url.path == "/queue" and "show" in query:
                return self.send(page_queue(app, flash, query["show"]))
            if url.path == "/queue":
                return self.send(page_queue(app, flash))
            if url.path == "/jobs":
                page = query.get("page", "1")
                return self.send(page_jobs(app, query.get("status", "active"), flash, query.get("q", "").strip(),
                                           int(page) if page.isdigit() else 1))
            if url.path == "/activity":
                return self.send(page_activity(app))
            if url.path == "/how":
                return self.send(page_how(app))
            if url.path == "/search":
                return self.send(page_search(app, flash))
            if url.path == "/profile":
                return self.send(page_profile(app, flash))
            if url.path == "/connect":
                return self.send(page_connect(app, flash))
            if url.path == "/resumes":
                return self.send(page_resumes(app, flash))
            if url.path == "/applications":
                return self.send(page_applications(app, query.get("outcome", ""), flash))
            if url.path == "/applications.csv":
                target = config.DATA_DIR / "applications-export.csv"
                history.export_sheet(target, app.tracker)
                return self.send(target.read_bytes(), ctype="text/csv",
                                 headers={"Content-Disposition": 'attachment; filename="applications.csv"'})
            if parts[0] == "runs" and len(parts) == 2 and re.fullmatch(r"(explore|research|people)-\d+", parts[1]):
                start = query.get("from", "0")
                return self.send(page_run(app, parts[1], int(start) if start.isdigit() else 0))
            if parts[0] == "job" and len(parts) == 3 and parts[1].isdigit() and parts[2] == "apply":
                return self.send(page_apply_yourself(app, int(parts[1]), flash))
            if parts[0] == "job" and len(parts) == 3 and parts[1].isdigit() and parts[2] == "final":
                return self.send(page_final(app, int(parts[1]), flash))
            if parts[0] == "job" and len(parts) == 3 and parts[1].isdigit() and parts[2] == "trace":
                return self.send(page_trace(app, int(parts[1]), query.get("run", "")))
            if parts[0] == "job" and len(parts) == 2 and parts[1].isdigit():
                job = app.tracker.get(int(parts[1]))
                if (job and not query.get("details") and job["status"] in ("prepared", "needs_you", "approved", "submitting")
                        and packets.load(job)):
                    return self.send(page_review(app, int(parts[1]), flash))
                return self.send(page_job(app, int(parts[1]), flash))
            if url.path == "/file":
                return self.send_file(query.get("path", ""))
            self.send(b"Not found", 404, "text/plain")

        def send_file(self, raw: str):
            roots = {(config.DATA_DIR / "applications").resolve(), resumes.folder().resolve()}
            path = Path(raw).resolve()
            if (not roots & set(path.parents) or not path.is_file()
                    or path.suffix not in (".pdf", ".png")):
                return self.send(b"Not found", 404, "text/plain")
            kind = "application/pdf" if path.suffix == ".pdf" else "image/png"
            self.send(path.read_bytes(), ctype=kind)

        def post(self):
            sent_origin = self.headers.get("Origin")
            if not self.host_ok() or (sent_origin and sent_origin not in (origin, f"http://localhost:{app.port}")):
                return self.send(b"Forbidden", 403, "text/plain")
            size = int(self.headers.get("Content-Length", 0))
            if size > 30 * 1024 * 1024:
                return self.send(b"Too large.", 413, "text/plain")
            raw = self.rfile.read(size)
            ctype = self.headers.get("Content-Type", "")
            self.uploads = []
            if ctype.startswith("multipart/form-data"):
                fields = self.multipart(raw, ctype)
            else:
                fields = parse_qs(raw.decode())
            one = {k: v[0] for k, v in fields.items()}
            if not secrets.compare_digest(one.get("token", ""), app.token):
                return self.send(b"Forbidden: reload the dashboard.", 403, "text/plain")
            if urlsplit(self.path).path.startswith("/assistant/api/"):
                try:
                    reply = self.chat_api(urlsplit(self.path).path, one)
                except ValueError as error:
                    reply = {"error": str(error)}
                return self.send(json.dumps(reply).encode(), ctype="application/json")
            if urlsplit(self.path).path == "/people/send":
                try:
                    person = people.mark_sent(app.tracker, int(one["job_id"]), one["person"],
                                              follow_up=bool(one.get("follow_up")))
                    target = people.compose_url(person, one.get("via", "gmail"), bool(one.get("follow_up")))
                except ValueError as error:
                    target = f"/job/{one.get('job_id', '')}?msg={quote(str(error)[:500])}#people"
                return self.send(b"", 303, headers={"Location": target})
            referer = urlsplit(self.headers.get("Referer") or "/")
            keep = {k: v[0] for k, v in parse_qs(referer.query).items() if k != "msg"}
            back = (referer.path or "/") + (f"?{urlencode(keep)}" if keep else "")
            if not self.headers.get("Referer") and one.get("job_id", "").isdigit():
                # The class platform's sandboxed frame sends no Referer: a form about a job
                # goes back to that job, not to Today.
                back = f"/job/{one['job_id']}"
            try:
                message, back = self.act(urlsplit(self.path).path, one, fields, back)
            except ValueError as error:
                message = str(error)
            back, _, tab = back.partition("#")  # The message goes in the query, before any #tab.
            if back.startswith("/job/") and not tab:  # Back to the tab the button was on.
                action = urlsplit(self.path).path
                tab = "t-people" if action.startswith("/people/") else "t-review" if action == "/first-read" else ""
            joiner = "&" if "?" in back else "?"
            self.send(b"", 303, headers={"Location": f"{back}{joiner}msg={quote(message[:500])}"
                                         + (f"#{tab}" if tab else "")})

        def multipart(self, raw: bytes, ctype: str) -> dict:
            message = BytesParser(policy=email_policy).parsebytes(
                f"Content-Type: {ctype}\r\n\r\n".encode() + raw)
            fields: dict[str, list[str]] = {}
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if part.get_filename():
                    self.uploads.append((part.get_filename(), part.get_payload(decode=True) or b""))
                elif name:
                    fields.setdefault(name, []).append(part.get_content().strip())
            return fields

        def chat_api(self, path: str, one: dict) -> dict:
            chat = int(one["chat"]) if one.get("chat", "").isdigit() else None
            if one.get("model") and one["model"] not in {*llm_models.TIERS.values(), app.turns.default_model()}:
                raise ValueError("Pick a model from the list.")
            from .chat import EFFORTS

            if one.get("effort") and one["effort"] not in EFFORTS:
                raise ValueError("Pick an effort from the list.")
            if path == "/assistant/api/send":
                if app.llm_missing:
                    raise ValueError("Connect Claude first (the Connect page).")
                return {"chat": app.turns.send(chat, one.get("text", ""), one.get("model", ""), one.get("effort", ""))}
            if path == "/assistant/api/stop" and chat:
                app.turns.stop(chat)
                return {"ok": True}
            if path == "/assistant/api/model" and chat:
                app.chats.update(chat, model=one.get("model", "") or app.turns.default_model(),
                                 effort=one.get("effort") or None)
                return {"ok": True}
            if path == "/assistant/api/delete" and chat:
                app.turns.stop(chat)
                app.chats.delete(chat)
                return {"ok": True}
            if path == "/assistant/api/card":
                chat_card(app, int(one.get("item", 0)), one.get("choice", ""))
                return {"ok": True}
            if path == "/assistant/api/reply":
                task = app.tracker.task(int(one.get("task_id", 0)))
                if task is None or task["status"] != "waiting":
                    raise ValueError("That task isn't waiting any more.")
                app.tracker.set_task(task["id"], answer=one.get("answer", ""))
                return {"ok": True}
            raise ValueError("Unknown action.")

        def act(self, path: str, one: dict, fields: dict, back: str) -> tuple[str, str]:
            tracker = app.tracker

            def to(page: str) -> str:  # Where a form goes after: Get started, when it was sent from there.
                return "/setup" if one.get("next") == "/setup" else page

            ids = [int(i) for raw in fields.get("ids", []) for i in raw.split(",") if i.strip().isdigit()]
            if path == "/connect/start":
                login = claude_login.start()
                if not login.url:
                    raise ValueError("Claude Code didn't start its sign-in: " + " ".join(login.output)[-200:])
                return "A Claude sign-in page opened in your browser. Approve it, then paste the code here.", to("/connect")
            if path == "/connect/code":
                info = claude_login.finish(one.get("code", ""))
                return f"Connected: {claude_login.describe(info)}.", to("/connect")
            if path == "/connect/logout":
                claude_login.logout()
                return "Signed out of Claude Code on this computer.", to("/connect")
            if path == "/discover":
                app.ensure_worker()
                tracker.add_task("discover")
                return ("Searching job sites (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Workable, "
                        "BambooHR, Jobvite, JazzHR, iCIMS) for your roles. Companies found are read on every "
                        "refresh from now on."), "/"
            if path == "/salaries":
                app.ensure_worker()
                tracker.add_task("salaries", arg="150")
                return ("Reading the pay range from your 150 best-ranked new postings (no Claude: just the "
                        "posting pages). Salaries show on Ranked jobs as they come in."), "/"
            if path == "/refresh":
                app.ensure_worker()
                tracker.add_task("refresh")
                return "Refreshing the job lists.", "/"
            if path == "/prepare":
                app.ensure_worker()
                tracker.add_task("prepare", int(one["job_id"]))
                # From a list, stay there (it shows what you asked for and how each went).
                return "Queued for preparation.", (back if back.startswith("/jobs") else f"/job/{int(one['job_id'])}")
            if path == "/prepare-top":
                count = max(1, min(20, int(one.get("count") or 3)))
                picks, passed = actions.top_picks(tracker, app.settings, count)
                app.ensure_worker()
                from .worker import TOP_PICK

                for job in picks:
                    tracker.add_task("prepare", job["id"], f"{TOP_PICK}2")
                skipped = (f" Passed over {len(passed)} ranked higher that may not be worth it "
                           f"(e.g. {passed[0]['title']} at {passed[0]['company']}: open a job to see why)."
                           if passed else "")
                return (f"Queued the {len(picks)} best-ranked job(s) for preparation, one per company.{skipped}"
                        if picks else f"Nothing to prepare: no found job at a company with room under its limit.{skipped}"), "/"
            if path == "/score":
                app.ensure_worker()
                tracker.add_task("score_matches")
                return "Ranking jobs against your description. This page shows the scores as they arrive.", "/jobs"
            if path == "/search":
                def words(key):
                    return [w.strip() for w in one.get(key, "").split(",") if w.strip()]

                threshold = int(one.get("fit_threshold") or app.settings.fit_threshold)
                age = one.get("max_posting_age_days", "").strip()
                message, refresh = actions.save_search(tracker, app.settings, {
                    "description": one.get("description", "").strip(),
                    "roles": words("roles"),
                    # Every field ticked is the same as none: no field filter.
                    "fields": [] if set(fields.get("fields", [])) >= set(sources.ALL_FIELDS) else fields.get("fields", []),
                    "job_types": fields.get("job_types", []),
                    "include_senior": "include_senior" in fields,
                    "locations": [l.strip() for l in one.get("locations", "").splitlines() if l.strip()],
                    "terms": words("terms"),
                    "max_posting_age_days": int(age) if age.isdigit() else None,
                    "exclude_companies": words("exclude_companies"),
                    "exclude_title_words": words("exclude_title_words"),
                    "fit_threshold": max(0, min(100, threshold)),
                    "resume_pages": 2 if one.get("resume_pages") == "2" else 1,
                    "people_kinds": [k for k in fields.get("people_kinds", []) if k in people.KINDS],
                    "people_per_job": int(one.get("people_per_job") or people.DEFAULT_PER_JOB),
                    "people_when": "approved" if one.get("people_when") == "approved" else "prepared",
                    "cover_letter": one.get("cover_letter") if one.get("cover_letter") in ("always", "required", "never")
                    else None,
                })
                if refresh:
                    app.ensure_worker()
                    tracker.add_task("refresh")
                    return message + " Follow it on Today.", "/"
                return message + " Rank them on the Ranked jobs page.", "/search"
            if path == "/setup/wants":
                if not one.get("description", "").strip():
                    raise ValueError("Say in a sentence or two what you're looking for: it's what jobs are ranked by.")
                if one.get("authorization") and "authorized_in_us" not in (
                        config.load_profile().get("work_authorization") or {}):
                    actions.set_work_authorization(tracker, one["authorization"])
                types = [t for t in fields.get("job_types", []) if t in ("internship", "full_time")]
                message, refresh = actions.save_search(tracker, app.settings, {
                    **config.load_search(),  # Only these change; the rest of Search stays as it was.
                    "description": one.get("description", "").strip(),
                    "job_types": types or ["internship", "full_time"],
                    "locations": [l.strip() for l in one.get("locations", "").splitlines() if l.strip()] or ["any"],
                    "terms": [w.strip() for w in one.get("terms", "").split(",") if w.strip()],
                })
                if refresh:
                    app.ensure_worker()
                    tracker.add_task("refresh", arg=None if app.llm_missing else "rank")
                    return "Saved. Finding jobs for it now.", "/setup"
                return message, "/setup"
            if path == "/setup/find":
                app.ensure_worker()
                tracker.add_task("refresh", arg=None if app.llm_missing else "rank")
                return "Finding jobs for your search.", "/setup"
            if path == "/setup/skip":
                config.DATA_DIR.mkdir(parents=True, exist_ok=True)
                (config.DATA_DIR / SETUP_SKIPPED).touch()
                return "Get started is out of your way. The “Getting started” link at the top brings it back.", "/"
            if path == "/setup/review-seen":
                config.DATA_DIR.mkdir(parents=True, exist_ok=True)
                (config.DATA_DIR / REVIEW_SEEN).touch()
                return "", back
            if path == "/stop-task":
                return tracker.stop_task(int(one["task_id"])), back
            if path == "/link":
                if app.llm_missing:
                    raise ValueError("Connect a model first (the Connect page): reading and preparing a job needs one.")
                job_id, queued, said = actions.prepare_link(tracker, one.get("url", ""))
                if queued:
                    app.ensure_worker()
                return said, f"/job/{job_id}"
            if path == "/start-worker":
                app.ensure_worker()
                return "Started background work: queued tasks will begin in a moment.", back
            if path == "/tray/clear":
                app.tray_seen = max((t["id"] for t in tracker.tasks(1)), default=0)
                return "", back
            if path == "/prepare-anyway-many":
                app.ensure_worker()
                for job_id in ids:
                    actions.prepare_anyway(tracker, job_id)
                return f"Preparing {len(ids)} job(s) anyway. Each shows on this page as it finishes.", "/"
            if path == "/prepare-anyway":
                app.ensure_worker()
                actions.prepare_anyway(tracker, int(one["job_id"]))
                return "Preparing anyway, with the fit check you read. This page shows the result.", \
                    f"/job/{int(one['job_id'])}"
            if path == "/first-read":
                app.ensure_worker()
                tracker.add_task("first_read", int(one["job_id"]))
                return "Reading it as the hiring manager. The result appears on this page.", back
            if path == "/people/find":
                app.ensure_worker()
                tracker.add_task("people", int(one["job_id"]))
                return "Looking for people to contact. They'll appear on this page.", back
            if path == "/people/edit":
                people.edit(tracker, int(one["job_id"]), one["person"],
                            {k: one.get(k, "") for k in ("email", "subject", "body", "linkedin_note", "follow_up")})
                return "Saved.", back
            if path == "/people/unsend":
                people.unmark(tracker, int(one["job_id"]), one["person"])
                return "Marked as not sent.", back
            if path == "/people/state":
                people.set_state(tracker, int(one["job_id"]), one["person"], one.get("state", ""))
                return ("Removed. They won't be suggested again for this company." if one.get("state") == "removed"
                        else "Saved."), back
            if path == "/letter":
                app.ensure_worker()
                tracker.add_task("letter", int(one["job_id"]))
                return "Writing a cover letter. It appears here when ready.", back
            if path == "/draft":
                app.ensure_worker()
                tracker.add_task("draft", int(one["job_id"]))
                return "Drafting the missing answers. You'll review them before anything is sent.", back
            if path == "/school-dates":
                dates = []
                for i in range(10):
                    if f"sy{i}" not in one and f"ey{i}" not in one:
                        break
                    both = [" ".join(p for p in (one.get(f"{m}{i}", ""), one.get(f"{y}{i}", "").strip()) if p)
                            for m, y in (("sm", "sy"), ("em", "ey"))]
                    if any(d and not re.search(r"\b(19|20)\d{2}\b", d) for d in both):
                        return "Each date needs a year (4 digits).", back
                    dates.append(tuple(both))
                filled, changed = actions.set_school_dates(tracker, dates)
                return f"Saved your school dates. Filled {filled} answer(s) in {changed} application(s).", back
            if path == "/fill-from-profile":
                filled, changed = packets.fill_from_profile(tracker)
                return (f"Filled {filled} answer(s) in {changed} application(s) from your profile." if filled else
                        "Nothing new to fill: the blanks left aren't in your profile or saved answers."), back
            if path in ("/resume-held", "/drop-held"):
                rows = tracker.db.execute(f"SELECT id FROM tasks WHERE status = 'stopped' AND result LIKE '{HELD}%'").fetchall()
                for row in rows:
                    if path == "/resume-held":
                        tracker.set_task(row["id"], status="queued", result="")
                    else:
                        tracker.set_task(row["id"], result="Stopped by you.")
                if path == "/resume-held" and rows:
                    app.ensure_worker()
                return (f"Resumed {len(rows)} task(s)." if path == "/resume-held" else
                        f"Discarded {len(rows)} held task(s). The jobs are still under New."), "/"
            if path == "/approve":
                done, errors = 0, []
                for job_id in ids:
                    try:
                        actions.approve(tracker, app.settings, job_id)
                        done += 1
                    except ValueError as error:
                        errors.append(f"#{job_id}: {error}")
                if len(ids) == 1 and done and back.startswith("/job/"):
                    return "Approved. This is exactly what will be sent: check it, then submit.", f"/job/{ids[0]}/final"
                return " ".join([f"Approved {done}." + (" Submit each from its final check (Approved tab)." if done else "")]
                                + errors), back
            if path == "/retry-group":
                app.ensure_worker()
                count = 0
                for job_id in ids:
                    job = tracker.get(job_id)
                    if job and job["status"] in ("failed", "needs_you", "filtered_out"):
                        tracker.move(job_id, job["status"], "found", reason="Queued again from Status.")
                        tracker.add_task("prepare", job_id)
                        count += 1
                return f"Queued {count} to prepare again.", "/status"
            if path == "/unapprove":
                job_id = int(one["job_id"])
                tracker.move(job_id, "approved", "prepared", reason=None)
                return "Back to editing: change what you need, then press Submit.", f"/job/{job_id}"
            if path == "/send":
                # Submit from the review page: you've read exactly what goes, so this approves and sends.
                job_id = int(one["job_id"])
                job = tracker.get(job_id)
                if job["status"] == "needs_you":
                    tracker.move(job_id, "needs_you", "prepared", reason=None)
                if tracker.get(job_id)["status"] == "prepared":
                    actions.approve(tracker, app.settings, job_id)
                app.ensure_worker()
                tracker.add_task("submit", job_id)
                return ("Submitting: Job Agent fills the form in its Chrome window and presses Submit. "
                        "This page shows the result."), f"/job/{job_id}"
            if path == "/revise":
                job_id = int(one["job_id"])
                note = (one.get("note") or "").strip()[:2000]
                if not note:
                    return "Say what to change.", f"/job/{job_id}"
                if tracker.get(job_id)["status"] == "approved":
                    tracker.move(job_id, "approved", "prepared", reason=None)
                app.ensure_worker()
                tracker.add_task("prepare", job_id, note)
                return "Claude is making your changes. This page updates when it's done.", f"/job/{job_id}"
            if path == "/submit":
                app.ensure_worker()
                for job_id in ids:
                    tracker.add_task("submit", job_id)
                return f"Submitting {len(ids)}. Watch the Chrome window and this page.", "/"
            if path == "/edit-all":
                job_id = int(one["job_id"])
                packet = packets.load(tracker.get(job_id))
                current = {a["key"]: a.get("value") for a in packet["answers"]} if packet else {}
                changed = 0
                for key, before in current.items():
                    if f"v:{key}" not in fields:
                        continue
                    sent = [v.replace("\r\n", "\n") for v in fields[f"v:{key}"]]  # Browsers send \r\n.
                    value = sent if len(sent) > 1 else sent[0]
                    same = (value or None) == (before or None) or (
                        isinstance(before, list) and [value] == before)
                    remember = bool(one.get(f"r:{key}"))
                    if same and not remember:
                        continue
                    actions.edit_answer(tracker, job_id, key, value, remember=remember)
                    changed += 1
                return (f"Saved {changed} change(s)." if changed else "Nothing changed."), back + "#t-application"
            if path == "/edit":
                value = fields.get("value", [""])
                value = value if len(value) > 1 else value[0]
                actions.edit_answer(tracker, int(one["job_id"]), one["key"], value,
                                    remember=bool(one.get("remember")))
                return "Saved.", back
            if path == "/reject":
                actions.reject(tracker, int(one["job_id"]))
                return "Rejected.", back
            if path == "/resolve":
                actions.resolve(tracker, int(one["job_id"]), one["outcome"])
                return "Updated.", back
            if path == "/skip":
                actions.skip(tracker, int(one["job_id"]))
                where = one.get("back", "")
                return ("Set aside: not interested. “Move back to New” on the Not interested tab undoes it.",
                        where if where.startswith("/jobs?") else back)
            if path == "/requeue":
                actions.requeue(tracker, int(one["job_id"]))
                return "Moved back to New.", back
            if path == "/outcome":
                tracker.set_outcome(int(one["job_id"]), one["outcome"], None, one.get("note", ""))
                return "Saved.", back
            if path == "/applied-date":
                tracker.set_applied_date(int(one["job_id"]), one["date"] + "T12:00:00+00:00")
                return "Applied date saved.", back
            if path == "/mark-applied":
                tracker.mark_applied(int(one["job_id"]), None, "you", "Marked applied by you.")
                return "Recorded as applied (dated today; set the real date below).", back
            if path == "/applications/import":
                if not self.uploads:
                    raise ValueError("Choose a CSV file.")
                name, data = self.uploads[0]
                target = config.DATA_DIR / "imports" / Path(name).name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                report = history.import_sheet(target, tracker, one.get("status_column") or None)
                return (f"From the “{report['status_column']}” column: {report['added']} added, "
                        f"{report['updated']} outcomes updated, {report['unchanged']} already recorded, "
                        f"{len(report['skipped'])} skipped (no status for you)."), "/applications"
            if path == "/resumes/upload":
                saved = [resumes.save_upload(name, data) for name, data in self.uploads]
                if not saved:
                    raise ValueError("Choose at least one PDF.")
                app.ensure_worker()
                for pdf in saved:
                    tracker.add_task("import_resume", arg=str(pdf))
                tracker.add_task("merge_resumes")
                return f"Reading {len(saved)} resume(s), then merging. This page updates itself.", to("/resumes")
            if path == "/resumes/merge":
                app.ensure_worker()
                tracker.add_task("merge_resumes")
                return "Merging.", "/resumes"
            if path == "/resumes/remove":
                resumes.remove(one["stem"])
                return "Removed. Merge again to update the proposal.", "/resumes"
            if path == "/resumes/accept":
                backup = resumes.accept()
                app.ensure_worker()
                tracker.add_task("sync_profile")
                return ("Saved as your master resume; updating your profile from it."
                        + (f" The previous one is in {shown(backup)}." if backup else "")), to("/resumes")
            if path == "/resumes/edit":
                resumes.edit_proposal(one.get("markdown", ""))
                return "Saved your edits to the proposal.", "/resumes"
            if path == "/resumes/master":
                backup = resumes.save_master(one.get("markdown", ""))
                message = "Saved your master resume."
                if backup:
                    message += f" The previous one is in {shown(backup)}."
                if not app.llm_missing:
                    app.ensure_worker()
                    tracker.add_task("sync_profile")
                    message += " Updating your profile facts from it."
                return message, "/resumes"
            if path == "/profile/authorization":
                auth = actions.set_work_authorization(tracker, one.get("choice", ""))
                return f"Saved: {auth['rule']}.", "/profile"
            if path == "/profile/save":
                name = one.get("file", "")
                actions.save_profile(tracker, name, one.get("content", ""))
                return f"Saved {name}.", "/profile"
            if path == "/resumes/discard":
                resumes.discard()
                return "Discarded the proposal.", "/resumes"
            if path == "/reply":
                tracker.set_task(int(one["task_id"]), answer=one.get("answer", ""))
                return "Sent to the agent.", back  # The job's page or Today, wherever you answered.
            raise ValueError("Unknown action.")

    return Handler


def serve(settings, port: int = 8770, start_worker: bool = True, host: str = "127.0.0.1") -> None:
    config.ensure_profile()
    app = Dashboard(settings, port)
    try:  # Filters and the already-applied check may have changed since the last run.
        sources.apply_filters(app.tracker, config.load_profile())
    except SystemExit:
        pass  # No profile yet.
    if start_worker:
        app.ensure_worker()
    server = ThreadingHTTPServer((host, port), handler_for(app))
    print(f"Dashboard: http://{host}:{port}/  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.stop_worker()
