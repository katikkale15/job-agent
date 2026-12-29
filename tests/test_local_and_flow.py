"""The local model's steps, salaries, and the Status page."""

import json

import pytest

from job_agent import config, dashboard, llm, prepare, salary
from job_agent.tracker import Tracker


@pytest.mark.parametrize("text, said", [
    ("The hourly pay range for this role is $40 - $50 per hour.", "$40–50/hr"),
    ("Base salary: $120,000—$150,000 USD", "$120k–150k/yr"),
    ("We raised $50 million in Series B. Pay: $35/hr", "$35/hr"),
    ("the $13 trillion USD construction industry", ""),
    ("Join us in 2027 for 40 hours a week", ""),
    ("£30,000 - £35,000 per annum", "£30k–35k/yr"),
])
def test_salary_reads_pay_transparency_lines_and_skips_other_money(text, said):
    assert salary.short(salary.find(text)) == said


def test_lever_pay_range_is_used_as_given():
    pay = salary.find("", {"salaryRange": {"min": 45, "max": 55, "currency": "usd", "interval": "per-hour-wage"}})
    assert salary.short(pay) == "$45–55/hr"


class Local:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.model, self.asked = reply, fail, "qwen-test", []

    def json(self, system, user, schema, name):
        self.asked.append(name)
        if self.fail:
            raise ConnectionError("Ollama isn't running")
        return self.reply


class Claude(llm.Model):
    def __init__(self):
        super().__init__()
        self.asked = []

    def _json(self, system, user, schema, name):
        self.asked.append(name)
        return {"answer": "from Claude"}


def test_local_tasks_go_to_the_local_model_and_others_to_claude():
    claude = Claude()
    claude.local, claude.local_tasks = Local({"answer": "local"}), ("match_scores",)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    assert claude.json("s", "u", schema, "match_scores") == {"answer": "local"}
    assert claude.json("s", "u", schema, "fit") == {"answer": "from Claude"}
    assert claude.asked == ["fit"]


def test_when_the_local_model_fails_claude_answers_but_a_prescreen_is_just_skipped():
    claude = Claude()
    claude.local, claude.local_tasks = Local(fail=True), ("match_scores", "prescreen")
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    assert claude.json("s", "u", schema, "match_scores") == {"answer": "from Claude"}
    with pytest.raises(ConnectionError):
        claude.json("s", "u", schema, "prescreen")
    assert claude.asked == ["match_scores"]


class Ctx:
    def __init__(self, tracker, reply):
        self.tracker = tracker
        self.llm = Claude()
        self.llm.local, self.llm.local_tasks = Local(reply), ("prescreen",)


def job_in(tmp_path):
    tracker = Tracker(tmp_path / "t.db")
    tracker.add_lead("https://x.example/1", "s", "Acme", "Research Intern", "NYC", ats="greenhouse")
    return tracker, tracker.all()[0]


class On:
    prescreen = True


POSTING = "Research internship, summer 2027. Applicants must be currently enrolled in a PhD program in CS."


def test_the_prescreen_sets_a_job_aside_only_for_a_rule_the_posting_states(tmp_path):
    tracker, job = job_in(tmp_path)
    ctx = Ctx(tracker, {"dealbreakers": [{"kind": "phd_only", "quote": "currently enrolled in a PhD program"}]})
    with pytest.raises(prepare.Stop) as stop:
        prepare.prescreen(ctx, job, POSTING, config.load_profile(), "", On(), {})
    assert stop.value.status == "filtered_out" and "PhD" in stop.value.reason


def test_a_dealbreaker_the_posting_doesnt_say_is_ignored(tmp_path):
    tracker, job = job_in(tmp_path)
    ctx = Ctx(tracker, {"dealbreakers": [{"kind": "no_visa_support", "quote": "we do not sponsor CPT or OPT"}]})
    prepare.prescreen(ctx, job, POSTING, config.load_profile(), "", On(), {})  # No Stop: goes on to Claude.
    assert json.loads(tracker.get(job["id"])["details"])["prescreen"]["dealbreakers"] == []


def test_prepare_anyway_skips_the_prescreen(tmp_path):
    tracker, job = job_in(tmp_path)
    ctx = Ctx(tracker, {"dealbreakers": [{"kind": "phd_only", "quote": "currently enrolled in a PhD program"}]})
    prepare.prescreen(ctx, job, POSTING, config.load_profile(), "", On(), {"prepare_anyway": True})
    assert ctx.llm.local.asked == []


def test_status_groups_jobs_by_why_they_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "DB_PATH", tmp_path / "t.db")
    tracker = Tracker(tmp_path / "t.db")
    for n, (title, reason) in enumerate([("Data Science Intern", "It asked you: “The site shows a CAPTCHA.”"),
                                         ("Robotics Intern", "It asked you: “The site sent a verification code to your email.”")]):
        tracker.add_lead(f"https://x.example/{n}", "s", "Acme", title, "NYC", ats="other")
        job = next(j for j in tracker.all() if j["title"] == title)
        tracker.move(job["id"], "found", "preparing")
        tracker.move(job["id"], "preparing", "needs_you", reason=reason)
    tracker.add_lead("https://x.example/9", "s", "Beta", "Quant Intern", "NYC", ats="workday")
    job = next(j for j in tracker.all() if j["title"] == "Quant Intern")
    tracker.move(job["id"], "found", "preparing")
    tracker.move(job["id"], "preparing", "failed", reason="HTTPStatusError: Client error '429 Too Many Requests'")
    page = dashboard.page_status(dashboard.Dashboard(config.Settings.from_env(require_model=False), 0), "").decode()
    for group in ("CAPTCHA (older run)", "Verification code (OTP)", "Site busy (asked to slow down)"):
        assert group in page
    assert "Retry 1" in page


def test_self_id_answers_follow_your_profile_in_the_forms_own_words():
    from job_agent import answers

    pick = answers.eeo_option
    assert pick("Gender identity (mark all that apply)", "Male", ["Man", "Woman", "I don't wish to answer"]) == "Man"
    assert pick("Are you a veteran or active member of the Armed Forces?", "I am not a protected veteran",
                ["Yes, I am a veteran or active member", "No, I am not a veteran or active member"]) == \
        "No, I am not a veteran or active member"
    assert pick("Disability", "No", ["Yes, I have a disability", "No, I do not have a disability"]) == \
        "No, I do not have a disability"
    assert pick("Race", "Asian", ["Asian", "White"]) == "Asian"
    assert pick("Race", "South Asian", ["Asian", "White"]) == "Asian"
    # "Asian" doesn't say which of these: left for you, never guessed.
    assert pick("Race/ethnic background", "Asian", ["East Asian", "South Asian", "Southeast Asian"]) is answers.AMBIGUOUS


def test_office_questions_follow_your_location_order():
    from job_agent import answers

    profile = {"preferences": {"location_order": ["New York", "Los Angeles", "Miami", "Las Vegas",
                                                  "San Francisco", "San Jose", "Chicago"]}}
    ask = lambda label, kind, options: answers.from_profile(  # noqa: E731
        {"key": "q", "label": label, "kind": kind, "options": options, "section": "", "required": True},
        profile, {"company": "X", "title": "Y"})
    assert ask("Which location are you applying for?", "select", ["Boston, MA", "Foster City, CA"])[0] == "Foster City, CA"
    assert ask("Which location are you applying for?", "select", ["Chicago, IL", "Santa Monica, CA"])[0] == "Santa Monica, CA"
    assert ask("Which offices would you be interested in?", "multiselect",
               ["Seattle", "Sunnyvale, CA", "New York, NY", "Other"])[0] == ["New York, NY", "Sunnyvale, CA", "Seattle"]
    assert ask("Current location", "text", []) is None


def test_how_you_heard_is_always_the_companys_own_careers_page():
    from job_agent import answers

    ask = lambda options, kind="select", company="SharkNinja": answers.careers_page(  # noqa: E731
        {"label": "How did you hear about us?", "kind": kind, "options": options}, {"company": company})
    assert ask(["Career Fair", "SharkNinja Career Website", "Google Job Search"]) == "SharkNinja Career Website"
    assert ask(["LinkedIn", "Company Website", "Other"]) == "Company Website"
    # A campus career site, a job board or a society's site isn't theirs: left for the usual answers.
    assert ask(["Campus Career Site", "CareerBuilder", "Built in Chicago", "Other"]) is None
    assert ask(["NSBE Careers- National Society of Black Engineers Career Site", "Other"]) is None
    assert ask([], kind="text", company="Zoox") == "Zoox's careers page"


def test_a_claude_usage_limit_unloads_the_local_model(monkeypatch):
    from job_agent import worker
    from job_agent.llm import UsageLimit

    unloaded = []

    class Local:
        def unload(self):
            unloaded.append(True)
            return ["qwen3.5:4b"]

    class Tracker:
        def stop_asked(self, _):
            return False

        def set_task(self, *a, **k):
            self.last = k

    class Ctx:
        tracker = Tracker()
        llm = type("M", (), {"local": Local()})()

    def work(_):
        raise UsageLimit("Claude AI usage limit reached")

    monkeypatch.setattr(worker, "_paused_until", [0.0])
    worker.finish({"id": 1}, Ctx(), lambda *_: None, work)
    assert unloaded and Ctx.tracker.last["status"] == "queued" and worker.paused()


def test_a_captcha_is_never_waited_on_and_the_summary_is_left_off():
    from job_agent import prepare, web

    agent = web.Explorer.__new__(web.Explorer)
    agent.replies, agent.ask = [], lambda q: (_ for _ in ()).throw(AssertionError("asked the user"))
    try:
        agent.ask_user("A human-verification check (CAPTCHA) is showing. Please complete it.")
        raise AssertionError("no Captcha raised")
    except web.Captcha:
        pass
    doc = {"sections": [{"kind": "paragraph", "title": "Summary", "text": "x"},
                        {"kind": "entries", "title": "Experience", "entries": []}]}
    assert [s["title"] for s in prepare.without_summary(doc)["sections"]] == ["Experience"]
    assert len(prepare.without_summary(doc, keep=True)["sections"]) == 2


def test_a_company_description_is_not_a_different_field():
    from job_agent import prepare

    assert not prepare.stands("different_field", "music company that partners with independent artists", ["Summer 2027"])
    assert not prepare.stands("different_field", "This internship supports our data team", ["Summer 2027"])
    assert prepare.stands("different_field", "This role is a mechanical design internship in CAD", ["Summer 2027"])


def test_a_term_dealbreaker_must_name_a_term():
    from job_agent import prepare

    for quote in ("full-time Research Scientist Interns", "over a 12-week internship"):
        assert not prepare.stands("wrong_term", quote, ["Summer 2027"])
    assert prepare.stands("wrong_term", "Start date: 1 March 2027", ["Summer 2027"])


def test_united_states_only():
    from job_agent.filters import location_ok

    us = ["United States"]
    for place in ("Seattle, WA", "Foster City, CA", "NYC", "Remote in USA", "Remote; United States", "Remote",
                  "Sunnyvale, TX, United States", "Cambridge, MA", "Shakopee, MN; Longmont, CO", ""):
        assert location_ok([place], us), place
    for place in ("Edinburgh, UK", "London, UK; Singapore", "Tokyo", "Toronto, ON, Canada", "Cambridge, UK",
                  "Brussels; London", "Paris, IDF, France", "Remote - EMEA"):
        assert not location_ok([place], us), place
    assert location_ok(["London, UK", "New York, NY"], us)  # Any US office is enough.


def test_giving_up_at_a_captcha_means_apply_yourself():
    import pytest
    from job_agent import web

    explorer = web.Explorer.__new__(web.Explorer)
    with pytest.raises(web.Captcha):
        explorer.give_up("A human-verification check (CAPTCHA) is on the page")
    with pytest.raises(web.StopRun):
        explorer.give_up("The posting is closed")


def test_a_phd_dealbreaker_must_say_phd():
    from job_agent import prepare

    assert not prepare.stands("phd_only", "Currently pursuing a Undergraduate degree", ["Summer 2027"])
    assert prepare.stands("phd_only", "Currently enrolled in a Doctorate Degree program", ["Summer 2027"])
    assert prepare.stands("phd_only", "Ph.D. student in related fields", ["Summer 2027"])


def test_a_cover_letter_is_a_plain_business_letter():
    from job_agent import latex, style

    text = "Dear Hiring Manager,\n\nFirst paragraph.\n\nSecond paragraph.\n\nSincerely,\nAda Lovelace"
    tex = latex.letter_tex(text, {"name": "Ada Lovelace", "email": "ada@example.com", "address": "1 Main St"},
                           {"company": "Acme", "location": "New York, NY", "title": "Data Intern"}, "June 1, 2027")
    assert "June 1, 2027" in tex and "Acme" in tex and "Re: Data Intern" in tex
    assert r"Sincerely,\\[30pt]" in tex and tex.count("Ada Lovelace") == 2  # sender block and signature
    assert "Second paragraph." in tex and "fontawesome" not in tex
    assert latex.letter_parts("Dear X,\n\nBody.\n\nBest regards, Ada", "Ada")[2] == "Best regards,"
    assert any("quoted back" in p for p in style.problems(
        'Dear X,\n\nOne line in the posting stood out to me: "establish baselines."', letter=True))


def test_a_degree_abbreviation_picks_the_forms_degree_name():
    from job_agent.forms import degree_option

    options = ["High School", "Associate's Degree", "Bachelor's Degree", "Master's Degree", "Doctor of Philosophy (Ph.D.)"]
    assert options[degree_option(options, "MS")] == "Master's Degree"
    assert options[degree_option(options, "B.Tech")] == "Bachelor's Degree"
    assert degree_option(["Bachelor of Science", "Bachelor of Technology"], "B.Tech") == 1
    assert degree_option(options, "Diploma") is None


def test_history_answers_that_mix_up_entries_block_approval():
    from job_agent.packets import history_problems

    profile = {"education": [
        {"school": "New York University", "degree": "MS", "start": "September 2026", "graduation": "April 2028"},
        {"school": "Vellore Institute of Technology", "degree": "B.Tech", "start": "August 2021", "graduation": "May 2025"}]}
    a = lambda label, value: {"label": label, "value": value}
    assert history_problems([a("Name and location of College", "New York University, New York, NY"),
                             a("Did you graduate?", "Yes")], profile)
    assert not history_problems([a("Name and location of College", "Vellore Institute of Technology, Chennai"),
                                 a("Did you graduate?", "Yes")], profile)
    assert history_problems([a("Dates of Employment (month/year - month/year)", "01/2025 - 09/2025"),
                             a("Why did you leave this job?", "Still employed")], profile)
    assert history_problems([a("Start Date Year", "2026"), a("End Date Year", "2025")], profile)
    assert not history_problems([a("Start Date Year", "2026"), a("End Date Year", "2028")], profile)
    assert history_problems([a("Please select the highest educational degree you have earned.", "Master's")], profile)
