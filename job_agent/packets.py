"""A packet is one prepared application: everything you approve, in one file.

data/applications/<id>-<slug>/packet.json holds the job, fit, every question
with its drafted answer and source, the documents and the checks. Approval
records a hash of the answers and documents; submit refuses if they changed
since.
"""

import hashlib
import json
import re
from pathlib import Path

from . import config
from .answers import from_profile
from .forms import norm

SCHEMA_VERSION = 1


def directory(job: dict) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", f"{job['company']}-{job['title']}".lower()).strip("-")
    return config.DATA_DIR / "applications" / f"{job['id']}-{slug[:60]}"


def save(packet: dict, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "packet.json"
    # Written whole, then swapped in: a crash mid-write never leaves half a packet.
    partial = folder / "packet.json.partial"
    partial.write_text(json.dumps(packet, indent=1, ensure_ascii=False), encoding="utf-8")
    partial.replace(path)
    return path


def load(job: dict) -> dict | None:
    folder = Path(job["packet_dir"]) if job.get("packet_dir") else directory(job)
    path = folder / "packet.json"
    if not path.exists():
        return None
    packet = json.loads(path.read_text(encoding="utf-8"))
    packet["_dir"] = str(folder)
    return packet


def store(packet: dict) -> None:
    folder = Path(packet.pop("_dir"))
    save(packet, folder)
    packet["_dir"] = str(folder)


def update(job: dict, change) -> dict:
    """Apply `change` to the packet as it is on disk now, and store it. A step that spends
    minutes on the model works out its part first and changes only that here, so what you
    edited or approved meanwhile stays."""
    packet = load(job)
    if packet is None:
        raise ValueError(f"Job {job['id']} has no packet.")
    change(packet)
    store(packet)
    return packet


def basis(inputs) -> str:
    """A short fingerprint of everything a step read. Stored with its result, it says whether
    that result still holds: a redo reuses what nothing it read has changed since."""
    return hashlib.sha1(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()[:12]


def content_hash(packet: dict) -> str:
    """What approval covers: every answer value plus the exact document files."""
    digest = hashlib.sha256()
    for answer in sorted(packet["answers"], key=lambda a: a["key"]):
        digest.update(json.dumps([answer["key"], answer.get("value")]).encode())
    for document in (packet.get("documents") or {}).values():
        if document and Path(document["pdf"]).exists():
            digest.update(Path(document["pdf"]).read_bytes())
    return digest.hexdigest()


def missing(packet: dict) -> list[dict]:
    """Required questions without an answer: these need you before approval."""
    return [a for a in packet["answers"] if a["required"] and a.get("value") in (None, "", [])]


def files(packet: dict) -> dict:
    return {kind: Path(doc["pdf"]) for kind, doc in (packet.get("documents") or {}).items() if doc}


CONSISTENT = re.compile(
    r"authori[sz]ed to work|sponsor|graduat|e-?mail|phone|first name|last name|gpa", re.I)


def _year(text) -> int | None:
    found = re.findall(r"\b(19|20)(\d\d)\b", str(text or ""))
    return int("".join(found[-1])) if found else None


def history_problems(answers: list[dict], profile: dict) -> list[str]:
    """Education and job-history answers that mix up entries: a degree in progress called
    finished, an ended job called current, a start and end year from two different degrees."""
    from datetime import date

    this_year = date.today().year
    degrees = profile.get("education") or []
    in_progress = [d for d in degrees if (_year(d.get("graduation")) or 0) > this_year
                   or ((_year(d.get("graduation")) or 0) == this_year and date.today().month < 6)]
    progress_schools = {re.sub(r"\W+", " ", (d.get("school") or "").lower()).strip() for d in in_progress}
    problems = []
    filled = [a for a in answers if a.get("value") not in (None, "", [])]
    for i, a in enumerate(filled):
        label, value = a["label"].lower(), str(a["value"]).lower()
        near = " ".join(str(b.get("value") or "").lower() for b in filled[max(0, i - 3):i])
        near = re.sub(r"\W+", " ", near)
        if re.search(r"did you graduate|degree (earned|completed|received)\?$", label) and value.startswith("yes") \
                and any(school and school in near for school in progress_schools):
            problems.append(f"“{a['label']}” says Yes, but the school just before it is a degree still in progress.")
        if re.search(r"highest.*(degree|education).*(earned|completed|received|have)", label) and in_progress \
                and re.search(r"master|\bms\b|m\.s|graduate degree", value) \
                and any(re.search(r"^m|master", (d.get("degree") or "").lower()) for d in in_progress):
            problems.append(f"“{a['label']}” is {a['value']!r}, but your master's is still in progress.")
        if "still employed" in value:
            dates = next((str(b.get("value")) for b in reversed(filled[:i])
                          if re.search(r"date", b["label"], re.I)), "")
            tail = dates.split("-")[-1] if "-" in dates else ""
            end = _year(tail)
            month = re.search(r"\b(\d{1,2})/", tail)
            ended = end and not re.search(r"present|current|now", tail, re.I) and (
                end < this_year or (end == this_year and month and int(month.group(1)) < date.today().month))
            if ended:
                problems.append(f"“{a['label']}” says still employed, but that job's dates end {tail.strip()}.")
    def education_row(a):  # Workday's work history uses startDate/endDate keys with the same labels.
        return not re.search(r"startDate|endDate|workExperience|jobTitle", a.get("key") or "")

    starts = [a for a in filled if education_row(a)
              and re.fullmatch(r"start date year|start year|from \(year\)", a["label"].strip().lower())]
    ends = [a for a in filled if education_row(a)
            and re.fullmatch(r"end date year|end year|to( \(actual or expected\))? \(year\)", a["label"].strip().lower())]
    if len(starts) == 1 and len(ends) == 1 and degrees:
        s_year, e_year = _year(starts[0]["value"]), _year(ends[0]["value"])
        pairs = {(_year(d.get("start")), _year(d.get("graduation"))) for d in degrees}
        if s_year and e_year and (s_year, e_year) not in pairs:
            problems.append(f"Education dates {s_year}–{e_year} don't match any one degree in your profile "
                            f"({', '.join(f'{a}–{b}' for a, b in sorted(pairs, key=str))}).")
    return problems


def consistency(packet: dict, profile: dict) -> list[str]:
    """Answers that contradict your profile or resume. These block approval."""
    problems = []
    for answer in packet["answers"]:
        if answer.get("value") in (None, "", []) or not CONSISTENT.search(answer["label"]):
            continue
        expected = from_profile({**answer}, profile, packet["job"])
        if expected and norm(str(expected[0])) != norm(str(answer["value"])):
            problems.append(f"“{answer['label']}” is {answer['value']!r}, "
                            f"but your profile says {expected[0]!r}.")
    problems += history_problems(packet["answers"], profile)
    resume = (packet.get("documents") or {}).get("resume")
    email = profile.get("contact", {}).get("email")
    if resume and email and email in config.read_master_resume():
        text = Path(resume["markdown"]).read_text(encoding="utf-8")
        if email not in text:
            problems.append("The tailored resume doesn't show your profile email.")
    return problems


def fill_from_profile(tracker, statuses=("prepared", "needs_you")) -> tuple[int, int]:
    """Blank answers your profile can now give (after you add school dates, say), filled in every
    prepared application: (answers filled, applications changed). Answers you or the model gave
    stay as they are, and an approved application isn't touched: its approval covers its answers."""
    filled = changed = 0
    profile = config.load_profile()
    for job in tracker.with_status(*statuses):
        packet = load(job)
        if not packet:
            continue
        here = config.for_job(profile, job)
        count = 0
        for answer in packet["answers"]:
            if answer.get("value") not in (None, "", []) or answer.get("source") not in ("blank", None):
                continue
            hit = from_profile({**answer}, here, packet["job"])
            if hit:
                answer["value"], answer["source"], answer["note"] = hit[0], "profile", "Filled from your profile."
                count += 1
        if count:
            store(packet)
            filled, changed = filled + count, changed + 1
            if job["status"] == "needs_you" and not missing(packet) and "question" in (job["reason"] or "").lower():
                tracker.move(job["id"], "needs_you", "prepared", reason="Ready for your review.")
    return filled, changed
