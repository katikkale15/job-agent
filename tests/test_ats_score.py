"""The ATS keyword match is code: the same resume and keywords always score the same."""

from job_agent import ats_score


def kw(term, importance="required", aliases=()):
    return {"term": term, "aliases": list(aliases), "importance": importance, "kind": "skill"}


def test_spellings_plurals_and_separators_match():
    text = "Built data pipelines in Python and C++; trained models with scikit learn on AWS. ML on k8s."
    for term in ("data pipeline", "Python", "C++", "scikit-learn", "Amazon Web Services", "machine learning",
                 "Kubernetes"):
        assert ats_score.found(kw(term), ats_score.clean(text)), term
    for term in ("C", "Java", "R", "SQL"):  # Whole words only: "C++" isn't C, "JavaScript" isn't Java.
        assert not ats_score.found(kw(term), ats_score.clean(text + " JavaScript")), term


def test_required_keywords_weigh_three_times():
    keywords = ats_score.usable([kw("Python"), kw("Spark", "preferred")])
    assert ats_score.score("Python", keywords)["score"] == 75
    assert ats_score.score("Spark", keywords)["score"] == 25
    assert ats_score.score("", keywords)["score"] == 0


def test_duplicates_by_any_spelling_are_one_keyword():
    keywords = ats_score.usable([kw("Machine learning"), kw("ML", aliases=["machine learning"]), kw(""), kw("x" * 80)])
    assert [k["term"] for k in keywords] == ["Machine learning"]


def test_compare_separates_cut_from_never_there():
    keywords = [kw("Python"), kw("SQL"), kw("Tableau", "preferred")]
    master = "Python and SQL for analytics."
    tailored = "Python for analytics."
    result = ats_score.compare(keywords, master, tailored, None, [{"title": "Experience"}], {})
    assert (result["before"]["score"], result["after"]["score"]) == (86, 43)
    assert result["dropped"] == ["SQL"]
    assert [m["term"] for m in result["absent"]] == ["Tableau"]
    assert not result["from_pdf"] and not result["parse"][0]["ok"]
    assert ats_score.compare([], master, tailored, None, [], {}) is None


def test_parse_checks_catch_lost_contact_details_and_odd_headings():
    words = " ".join(["experience"] * 60)
    checks = {c["check"]: c for c in ats_score.parse_checks(
        f"jane@example.com {words} 212 555 0100", words,
        [{"title": "Experience"}, {"title": "Stuff I Built"}, {"title": "Skills"}],
        {"email": "jane@example.com", "phone": "(212) 555-0100"})}
    assert checks["Your email reads correctly"]["ok"] and checks["Your phone number reads correctly"]["ok"]
    assert not checks["Section headings are ones parsers recognize"]["ok"]
    assert "Stuff I Built" in checks["Section headings are ones parsers recognize"]["detail"]
    lost = {c["check"]: c for c in ats_score.parse_checks("short", words, [], {"email": "jane@example.com"})}
    assert not lost["Text can be pulled out of the PDF"]["ok"] and not lost["Your email reads correctly"]["ok"]


def test_a_job_title_never_counts_as_required():
    keywords = ats_score.usable([{"term": "Data Science Intern", "aliases": [], "importance": "required", "kind": "title"}])
    assert keywords[0]["importance"] == "preferred"


def test_a_stray_space_inside_a_word_from_pdf_kerning_still_matches():
    assert ats_score.found(kw("PyTorch"), ats_score.clean("Python, SQL, PyT orch, Git"))
    assert not ats_score.found(kw("Java"), ats_score.clean("JavaScript"))
