"""School dates set once fill every prepared application waiting on them."""

import json

import yaml

from job_agent import actions, answers, config, packets
from job_agent.tracker import Tracker


def test_month_year_reads_terms_and_bare_years():
    assert answers.month_year("Fall 2026") == ("September", "2026")
    assert answers.month_year("Apr 2028") == ("April", "2028")
    assert answers.month_year("2021") == (None, "2021")
    assert answers.month_year("") == (None, None)


def test_school_dates_go_into_the_profile_and_fill_waiting_applications(tmp_path):
    tracker = Tracker(tmp_path / "t.db")
    tracker.add_lead("https://x.example/1", "s", "Acme", "ML Intern", "NYC", ats="greenhouse")
    job = tracker.all()[0]
    tracker.move(job["id"], "found", "preparing")
    tracker.move(job["id"], "preparing", "prepared")
    job = tracker.get(job["id"])
    blank = {"kind": "text", "required": True, "options": [], "section": "page", "description": "", "value": None, "source": "blank", "note": ""}
    folder = packets.directory(job)
    packets.save({"job": dict(job), "answers": [
        {**blank, "key": "start-year--0", "label": "Start date year"},
        {**blank, "key": "end-year--0", "label": "End date year"},
        {**blank, "key": "why_us", "label": "Why us?"}]}, folder)
    tracker.db.execute("UPDATE jobs SET packet_dir = ? WHERE id = ?", (str(folder), job["id"]))
    tracker.db.commit()
    degrees = len(config.load_profile()["education"])
    dates = [("September 2024", "May 2026")] + [("", "")] * (degrees - 1)
    assert actions.set_school_dates(tracker, dates) == (2, 1)
    assert actions.set_school_dates(tracker, dates) == (0, 0)  # Saved twice: one block, nothing new.
    text = (config.PROFILE_DIR / "profile.yaml").read_text()
    assert text.count("education:") == 1 and text.count(actions.SCHOOL_NOTE) == 1
    assert yaml.safe_load(text)["education"][0]["start"] == "September 2024"
    saved = json.loads((folder / "packet.json").read_text())
    by_key = {a["key"]: a for a in saved["answers"]}
    assert by_key["start-year--0"]["value"] == "2024" and by_key["end-year--0"]["value"] == "2026"
    assert by_key["why_us"]["value"] is None  # Not the profile's to answer.
