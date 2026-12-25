"""Command line entry point: setup, refresh, prepare, resumes, history, dashboard, worker, status, demo."""

import argparse
import shutil
from datetime import datetime
from pathlib import Path

from . import config
from .tracker import Tracker
from .worker import DB_PATH, browser_lock


def cmd_setup(_args) -> None:
    if config.ensure_profile():
        print("Created profile/ with your job preferences template.")
    env = config.ROOT / ".env"
    if not env.exists():
        shutil.copy(config.ROOT / ".env.example", env)
        print("Created .env from .env.example.")
    print(
        "\nNext: uv run job-agent dashboard, then follow its steps:\n"
        "  1. Connect Claude (your Claude plan via Claude Code, or an API key).\n"
        "  2. Resumes: upload your resume PDF(s) and accept the master resume.\n"
        "  3. Search: describe the jobs you want, and save."
    )


def cmd_status(_args) -> None:
    rows = [r for r in Tracker(DB_PATH).all()
            if getattr(_args, "all", False) or r["status"] not in ("found", "filtered_out", "closed")]
    if not rows:
        print("No jobs tracked yet.")
        return
    print(f"\n{'id':>4}  {'status':<11} {'company':<24} {'title':<40} updated")
    for r in rows:
        print(f"{r['id']:>4}  {r['status']:<11} {(r['company'] or '')[:24]:<24} "
              f"{(r['title'] or '')[:40]:<40} {r['updated_at'][:16]}")
        if r["status"] in ("failed", "needs_you", "skipped", "filtered_out") and r["reason"]:
            print(f"{'':>17}{r['reason'][:110]}")


def cmd_refresh(args) -> None:
    from .sources import refresh

    counts = refresh(Tracker(DB_PATH), config.load_profile(), boards=args.boards)
    print(f"{counts['new']} new, {counts['closed']} closed, {counts['seen']} already known, "
          f"{counts['filtered']} filtered out.")


def cmd_prepare(args) -> None:
    from . import actions, people
    from .prepare import prepare, wants_people
    from .worker import Context

    settings = config.Settings.from_env(require_model=False)
    tracker = Tracker(DB_PATH)
    # As the dashboard's "Prepare top matches": best ranked, one per company, within the limits.
    ids = args.job_ids or [j["id"] for j in actions.top_picks(tracker, settings, args.top)[0]]
    with browser_lock():
        ctx = Context(settings, tracker, require_model=True)
        try:
            for job_id in ids:
                job = tracker.get(job_id)
                print(f"\n-- #{job_id} {job['title']} at {job['company']}")
                if prepare(job_id, ctx, print) in ("prepared", "needs_you") and wants_people(ctx, job_id):
                    people.refresh(job_id, ctx, print)  # The worker does this as a task of its own.
        finally:
            print(f"\nModel calls: {ctx.llm.calls}, spent ${ctx.llm.spent_usd:.4f}")
            ctx.close()


def cmd_resumes(args) -> None:
    from . import resumes
    from .llm import NOT_SET_UP, client

    def model():
        llm = client(config.Settings.from_env())
        if llm is None:
            raise SystemExit(NOT_SET_UP)
        return llm

    if args.action == "import":
        if not args.pdfs:
            raise SystemExit("Give one or more PDF paths.")
        llm = model()
        for name in args.pdfs:
            source = Path(name).expanduser()
            pdf = resumes.save_upload(source.name, source.read_bytes())
            details = resumes.parse(llm, pdf)
            print(f"{pdf.name}: content through {details['latest_date']}; checks {details['checks']}")
        args.action = "merge"
    if args.action == "merge":
        proposal = resumes.propose()
        print(f"Proposal from {len(proposal['sources'])} version(s): profile/resume.proposed.md")
        for line in proposal["changes"]:
            print(f"  - {line}")
        for kept in proposal["kept"]:
            print(f"  + kept from {kept['from']}: {kept['line'][:110]}")
        if any(proposal["checks"].values()):
            print(f"  ! not found in any resume: {proposal['checks']}")
        print("Review it, then: uv run job-agent resumes accept")
    elif args.action == "accept":
        from . import profile_sync

        backup = resumes.accept()
        print("profile/resume.md updated." + (f" Previous: {backup}" if backup else ""))
        print("Updating your profile from it:")
        profile_sync.sync(model())
    elif args.action == "sync":
        from . import profile_sync

        profile_sync.sync(model())
    elif args.action == "discard":
        resumes.discard()
        print("Proposal discarded.")
    elif args.action == "list":
        for v in resumes.parsed():
            print(f"{v['latest_date'] or 'unknown':>8}  {v['source']}")


def cmd_history(args) -> None:
    from . import history

    tracker = Tracker(DB_PATH)
    if args.action == "import":
        if not args.file:
            raise SystemExit("Give the CSV file to import.")
        report = history.import_sheet(Path(args.file).expanduser(), tracker, args.status_column)
        print(f"Read your statuses from the {report['status_column']!r} column.")
        print(f"{report['added']} applications added, {report['updated']} outcomes updated, "
              f"{report['unchanged']} already recorded.")
        if report["unknown_dates"]:
            print(f"{report['unknown_dates']} had no date: dated today (so they count toward company "
                  "caps) and marked unknown. Set real dates on the dashboard's Applications page.")
        for line in report["skipped"]:
            print(f"  skipped: {line}")
    elif args.action == "export":
        target = Path(args.file or "data/applications-export.csv").expanduser()
        print(f"Wrote {history.export_sheet(target, tracker)} applications to {target}")
    else:
        stats = history.summary(tracker)
        print(f"{stats['total']} applications · {stats['response_rate']}% heard back · "
              f"{stats['positive_rate']}% OA/interview/offer")
        for job in tracker.applications():
            known = "" if job["applied_date_known"] else "?"
            print(f"  {(job['submitted_at'] or '')[:10]}{known:1} {job['outcome'] or 'applied':<11} "
                  f"{(job['company'] or '')[:24]:<24} {(job['title'] or '')[:40]}")


def cmd_ats(args) -> None:
    """Score your master resume (and a resume PDF, if given) on any posting's keywords."""
    import sys

    from . import ats_score, latex, llm
    from .sources import html_to_text, http

    source = args.posting
    if source == "-":
        posting = sys.stdin.read()
    elif source.startswith(("http://", "https://")):
        with http() as client:  # A page that needs JavaScript comes back thin: save its text to a file instead.
            response = client.get(source)
            response.raise_for_status()
            posting = html_to_text(response.text)
    else:
        posting = Path(source).read_text(encoding="utf-8")
    if len(posting.split()) < 80:
        raise SystemExit("That posting has under 80 words of text. Copy the posting into a .txt file and pass "
                         "that (or - to read it from standard input).")
    model = llm.client(config.Settings.from_env(require_model=False))
    if model is None:
        raise SystemExit(llm.NOT_SET_UP)
    keywords = ats_score.keywords_for(model, posting, args.title or "")
    master = config.read_master_resume()
    pdf = args.resume
    text = ats_score.pdf_text(pdf) if pdf else master
    doc = latex.from_markdown(master)
    result = ats_score.compare(keywords, master, text, pdf, doc.get("sections") or [],
                               config.load_profile().get("contact") or {})
    if result is None:
        raise SystemExit("No keywords came back for that posting.")
    print(ats_score.report(result))


def cmd_dashboard(args) -> None:
    from .dashboard import serve

    serve(config.Settings.from_env(require_model=False), args.port)


def cmd_worker(_args) -> None:
    from .worker import serve

    def log(text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{stamp}] {text}", flush=True)

    serve(config.Settings.from_env(require_model=False), log)


def cmd_demo(args) -> None:
    """A rehearsable demo in its own folder (profile/ and data/), never your own profile and data.
    `demo` empties it and opens the app as a new user first sees it, on Get started; `demo save`
    keeps a finished run, and `demo restore` brings that run back (the fallback on the day)."""
    import os
    import socket
    import subprocess
    import sys
    import time
    import webbrowser

    from .dashboard import SETUP_STEPS

    home = (config.ROOT / (args.home or ".demo-live")).resolve()
    saved = home.with_name(home.name + ".saved")
    named = "" if home.name == ".demo-live" else f" --home {home.name}"
    if home in (config.HOME.resolve(), config.ROOT.resolve()) or home.name == ".demo":
        raise SystemExit(f"{home} holds real data; use a demo home with made-up data (e.g. .demo-live).")
    ignore = shutil.ignore_patterns("worker.lock", "browser-profile", "*.saved")
    if args.action == "save":
        if not (home / "profile").exists():
            raise SystemExit(f"No demo home at {home} to save.")
        shutil.rmtree(saved, ignore_errors=True)
        shutil.copytree(home, saved, ignore=ignore)
        print(f"Saved the demo as it is now. `uv run job-agent demo restore{named}` brings it back.")
        return
    url = f"http://127.0.0.1:{args.port}/"
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", args.port)) == 0:
            raise SystemExit(f"Port {args.port} is in use: stop the running demo dashboard first.")
    if args.action == "fresh":
        # Emptied, so only a demo folder (ignored by git) and never the README's screenshot demo.
        if not home.name.startswith(".demo-") or home.name == ".demo-readme" or home.parent != config.ROOT:
            raise SystemExit("A fresh demo empties its folder: use one named .demo-something in the app's folder.")
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir()
        print(f"A fresh demo, as a new user first sees the app: {url}\nGet started walks you through:")
        for n, (_, title) in enumerate(SETUP_STEPS, 1):
            print(f"  {n}. {title}")
        print(f"After a good run, `uv run job-agent demo save{named}` keeps it to fall back on.\n", flush=True)
    elif saved.exists():
        shutil.rmtree(home, ignore_errors=True)
        shutil.copytree(saved, home, ignore=ignore)
        print(f"Restored the saved demo: {url}", flush=True)
    else:
        raise SystemExit(f"No saved demo for {home.name}: `uv run job-agent demo save{named}` keeps one after a run.")
    env = {**os.environ, "JOB_AGENT_HOME": str(home)}
    server = subprocess.Popen([sys.executable, "-m", "job_agent.cli", "dashboard", "--port", str(args.port)], env=env)
    for _ in range(100):  # Opened once it answers, so the first page isn't an error.
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", args.port)) == 0:
                webbrowser.open(url)
                break
        if server.poll() is not None:
            break
        time.sleep(0.1)
    try:
        server.wait()
    except KeyboardInterrupt:
        server.wait()


def cmd_demo_site(args) -> None:
    from .demo_site import serve

    serve(args.port)


def main() -> None:
    parser = argparse.ArgumentParser(prog="job-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="Create profile/ and .env from the examples.")
    status = sub.add_parser("status", help="List tracked jobs past the found stage.")
    status.add_argument("--all", action="store_true", help="Include found, filtered and closed jobs.")
    refresh = sub.add_parser("refresh", help="Pull the master job list (Simplify lists).")
    refresh.add_argument("--boards", action="store_true",
                         help="Also read every known company's job board (Greenhouse, Lever, Ashby and more).")
    prep = sub.add_parser("prepare", help="Prepare packets for found jobs (no submitting).")
    prep.add_argument("job_ids", nargs="*", type=int)
    prep.add_argument("--top", type=int, default=1, help="The N best-ranked jobs, one per company (default 1).")
    res = sub.add_parser("resumes", help="Build the master resume from resume PDFs.")
    res.add_argument("action", choices=["import", "merge", "accept", "discard", "list", "sync"])
    res.add_argument("pdfs", nargs="*", help="PDF files (for import).")
    hist = sub.add_parser("history", help="Your applications: list, import a job sheet, export.")
    hist.add_argument("action", choices=["list", "import", "export"])
    hist.add_argument("file", nargs="?", help="CSV to import, or where to export.")
    hist.add_argument("--status-column", help="The sheet column with your statuses.")
    ats = sub.add_parser("ats", help="ATS keyword match of your resume against any posting.")
    ats.add_argument("posting", help="The posting: a .txt file, a URL, or - for standard input.")
    ats.add_argument("--resume", help="A resume PDF to score after your master resume (default: only the master).")
    ats.add_argument("--title", help="The job title, if the posting text doesn't say it.")
    dash = sub.add_parser("dashboard", help="Open the local dashboard (starts the worker).")
    dash.add_argument("--port", type=int, default=8770)
    sub.add_parser("worker", help="Run queued tasks (the dashboard starts this for you).")
    rehearse = sub.add_parser("demo", help="Open a fresh demo on Get started, as a new user first sees the app "
                                           "(`demo save` keeps a run; `demo restore` brings it back).")
    rehearse.add_argument("action", nargs="?", choices=["fresh", "save", "restore"], default="fresh")
    rehearse.add_argument("--home", help="The demo's folder (default .demo-live).")
    rehearse.add_argument("--port", type=int, default=8771)
    demo = sub.add_parser("demo-site", help="Serve a fake job board for safe testing.")
    demo.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    {
        "setup": cmd_setup,
        "status": cmd_status,
        "refresh": cmd_refresh,
        "prepare": cmd_prepare,
        "resumes": cmd_resumes,
        "history": cmd_history,
        "ats": cmd_ats,
        "dashboard": cmd_dashboard,
        "worker": cmd_worker,
        "demo": cmd_demo,
        "demo-site": cmd_demo_site,
    }[args.command](args)


if __name__ == "__main__":
    main()
