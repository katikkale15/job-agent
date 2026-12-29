"""Draft an answer for every form question, and record where each came from.

Order: your profile (code, no model) → answers you saved → answers you
approved on earlier applications → the model, for what's left. The model must
pick listed options and say when the material doesn't support an answer; a
required question it can't answer is left for you in the dashboard.
"""

import hashlib
import json
import re
from datetime import date

from . import config, style, trace
from .forms import norm, pick_option

APPROVED_BANK = config.DATA_DIR / "approved-answers.json"
# Greenhouse's degree list, for forms where the degree field is typed into.
DEGREE_NAMES = ["Associate's Degree", "Bachelor's Degree", "Master's Degree",
                "Master of Business Administration (M.B.A.)", "Doctor of Philosophy (Ph.D.)"]
# Visa or work sponsorship, not "grants, sponsorships" or "company-sponsored".
VISA_SPONSORSHIP = (r"(visa|immigration|employment|work|h-?1b|status)\b[^?]*sponsor|"
                    r"sponsor[^?]*\b(visa|immigration|employment|work|h-?1b)|"
                    r"(require|need)s?\b[^?]{0,20}sponsorship")
US = re.compile(r"\b(united states|u\.?s\.?a?\.?|america)\b", re.I)
OTHER_COUNTRY = re.compile(
    r"\b(canada|united kingdom|u\.?k\.?|britain|england|ireland|india|germany|france|netherlands|spain|"
    r"italy|switzerland|poland|europe|european union|eu|eea|australia|new zealand|singapore|japan|china|"
    r"hong kong|israel|mexico|brazil|uae|dubai)\b", re.I)
ACKNOWLEDGE = re.compile(r"privacy|gdpr|consent|code of conduct|acknowledg|terms|data protection", re.I)
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
DECLINE = re.compile(r"decline|don'?t wish|do not wish|prefer not|not to (answer|say|disclose)", re.I)
# Kinds that are the same answer wherever the question appears (not essays).
REUSABLE_KINDS = ("select", "multiselect", "search", "text")


def is_cover_letter(field: dict) -> bool:
    return field["kind"] == "file" and "cover" in field["label"].lower()


def is_resume(field: dict) -> bool:
    return field["kind"] == "file" and bool(re.search(r"resume|\bcv\b", field["label"], re.I))


def fingerprint(field: dict) -> str:
    """Identity of a question by its wording and choices, not its form position."""
    text = "|".join([norm(field["label"]), field["kind"],
                     ",".join(sorted(norm(o) for o in field.get("options", [])))])
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def load_bank() -> dict:
    if not APPROVED_BANK.exists():
        return {}
    return json.loads(APPROVED_BANK.read_text(encoding="utf-8"))


# Labels that only make sense for one entry of a list (which degree, which job): not reusable.
ROW_SPECIFIC = re.compile(r"^(education history: )?(start|end|from|to)( date)?( \(actual or expected\))?"
                          r"( \((day|month|year)\)| (day|month|year))$|\((day|month|year)\)$"
                          # A bare "Degree", "Company" or "School" belongs to one row of a repeated block.
                          r"|^(education history: )?(degree|company|company name|current company|employer|school"
                          r"|school or university|university|job title|title|position|field of study|major)$", re.I)


def remember_approved(answers: list[dict]) -> None:
    """Answers you approved become reusable for the same question elsewhere."""
    bank = load_bank()
    for answer in answers:
        if ROW_SPECIFIC.search(answer["label"].strip()) or EDUCATION_ROW.match(answer["key"]):
            continue  # "End date year" means a different degree on the next form: never reused.
        if (answer["kind"] in REUSABLE_KINDS and answer.get("value") not in (None, "", [])
                and answer["source"] != "model-essay" and len(str(answer["value"])) < 200):
            bank[answer["fingerprint"]] = {"label": answer["label"], "value": answer["value"]}
    APPROVED_BANK.parent.mkdir(parents=True, exist_ok=True)
    APPROVED_BANK.write_text(json.dumps(bank, indent=1, sort_keys=True), encoding="utf-8")


def yes_no(flag) -> str | None:
    return None if flag is None else ("Yes" if flag else "No")


# A term in place of a month ("Fall 2026"): when it usually starts, for a start date.
TERM_MONTH = {"fall": "September", "autumn": "September", "spring": "January", "winter": "January", "summer": "June"}


def month_year(text) -> tuple[str | None, str | None]:
    """("September", "2026") from "Sep 2026", "September 2026" or "Fall 2026"; a bare year
    ("2021") keeps its year, with no month: the year is still an answer."""
    text = str(text or "")
    match = re.search(r"([A-Za-z]+)\.?\s+(\d{4})", text)
    if not match:
        year = re.search(r"\b(19|20)\d{2}\b", text)
        return None, year.group(0) if year else None
    word = match.group(1).lower()
    month = TERM_MONTH.get(word) or next((m for m in MONTHS if m.lower().startswith(word[:3])), None)
    return month, match.group(2)


def still_student(month: str | None, year: str | None) -> str | None:
    if not year:
        return None
    from datetime import date

    finish = (int(year), MONTHS.index(month) + 1 if month in MONTHS else 12)
    today = date.today()
    return "Yes" if finish >= (today.year, today.month) else "No"


# The term a month falls in, the way schools and forms name graduations.
SEASONS = {"January": "Winter", "February": "Spring", "March": "Spring", "April": "Spring", "May": "Spring",
           "June": "Summer", "July": "Summer", "August": "Summer", "September": "Fall", "October": "Fall",
           "November": "Fall", "December": "Fall"}


def graduation(profile: dict) -> tuple[str | None, str | None]:
    return month_year((profile.get("education") or [{}])[0].get("graduation"))


def degree_option(degree: str, options: list[str]) -> str | None:
    """'B.S. Computer Science' → "Bachelor's Degree"; 'Master of Science' → "Master's Degree"."""
    from .filters import DEGREES

    level = next((lvl for marker, lvl in DEGREES.items() if marker in f" {degree.lower()} "), None)
    # Most specific first: "master" alone would also match "Master of Business Administration".
    prefer = {"Bachelor's": ["bachelor's", "bachelor"], "Master's": ["master's", "master of science", "master"],
              "PhD": ["philosophy", "ph.d", "doctor"], "MBA": ["business administration", "mba"],
              "Associate's": ["associate"]}.get(level or "", [])
    for word in prefer:
        for option in options:
            text = option.lower()
            if word in text and (level == "MBA" or "business administration" not in text):
                return option
    return None


def sponsorship_answer(label: str, auth: dict) -> str | None:
    """'...to begin working?' asks about now; 'in the future' about later; 'now or in the
    future' about either."""
    now, later = auth.get("requires_sponsorship_now"), auth.get("requires_sponsorship_future")
    if now is None and later is None:
        return None
    asks_future = re.search(r"future|later|long[- ]term|at any (point|time)|ever", label)
    asks_now = re.search(r"\bnow\b|begin|start|current|immediate|at this time|today", label)
    if asks_future and not asks_now:
        return yes_no(later)
    if asks_now and not asks_future:
        return yes_no(now)
    return yes_no(bool(now) or bool(later))


EDUCATION_ROW = re.compile(r"^(school|degree|discipline|start-year|end-year|start-month|end-month)--(\d+)$")


ROW_PARTS = {"school": "school", "degree": "degree", "discipline": "field of study", "start-year": "start year",
             "end-year": "end year", "start-month": "start month", "end-month": "end month"}


def education_row(field: dict, profile: dict) -> str | None:
    """Which of your degrees a form's education row is for ("Master of Science, New York
    University"): the form numbers its rows, and "#1" or "#2" says nothing to you."""
    row = EDUCATION_ROW.match(field["key"])
    if not row:
        return None
    degrees, index = profile.get("education") or [], int(row.group(2))
    if index >= len(degrees):
        return f"degree {index + 1} (your resume lists {len(degrees)})"
    return ", ".join(part for part in (degrees[index].get("degree"), degrees[index].get("school")) if part)


def row_note(field: dict, profile: dict) -> str:
    """Why an education row's part is blank, naming the degree it belongs to."""
    part = ROW_PARTS[EDUCATION_ROW.match(field["key"]).group(1)]
    return unlisted_note(field) or (f"Your resume doesn't give the {part} of your {education_row(field, profile)}: "
                                    "enter it yourself (or add it to profile.yaml's education).")


def unlisted_note(field: dict) -> str:
    """Your school or field is known but this form's search didn't offer it (and has no Other)."""
    missing = field.get("unlisted") or {}
    if not missing.get("value") or missing.get("instead"):
        return ""
    return (f"“{missing['value']}” (from your resume) didn't come up in this form's search, and it offers "
            "no Other: pick the closest yourself.")


AMBIGUOUS = object()
GENDER = {"male": r"^(male|man|men)\b", "man": r"^(male|man|men)\b",
          "female": r"^(female|woman|women)\b", "woman": r"^(female|woman|women)\b"}


def eeo_option(label: str, value: str, options: list[str]):
    """The option that says what your profile says, in this form's words; AMBIGUOUS when the form
    splits your answer into choices the profile doesn't decide between ("Asian" with East, South
    and Southeast Asian listed); None to fall back to plain matching. Forms word these many ways:
    "Male"/"Man", "No"/"No, I am not a veteran or active member", "I am not a protected veteran"."""
    said, label = norm(value), label.lower()
    plain = [(o, norm(o)) for o in options]
    if re.search(r"gender|\bsex\b", label) and said in GENDER:
        hit = next((o for o, n in plain if re.search(GENDER[said], n)), None)
        return hit
    if re.search(r"veteran|armed forces|military", label):
        negative = said.startswith("no") or " not " in f" {said} "
        if negative:
            never = next((o for o, n in plain if re.search(r"\bnot a veteran\b|\bnever served\b", n)), None)
            if never and not re.search(r"protected", said):  # "Not a veteran" beats "a veteran, just not protected".
                return never
            return next((o for o, n in plain if re.match(r"no\b", n) or
                         (re.search(r"\bnot\b", n) and re.search(r"veteran|member|served", n))), None)
    if re.search(r"disabilit", label) and said in ("no", "none"):
        return next((o for o, n in plain if re.match(r"no\b", n) or re.search(r"do not have|don t have", n)), None)
    if re.search(r"race|ethnic", label):
        exact = next((o for o, n in plain if n == said), None)
        if exact:
            return exact
        close = [o for o, n in plain if re.search(rf"\b{re.escape(said)}\b", n)]
        if len(close) == 1:
            return close[0]
        if len(close) > 1:
            return AMBIGUOUS
        # Your profile is more specific than the form ("South Asian" when it lists only "Asian").
        wider = [o for o, n in plain if n and re.search(rf"\b{re.escape(n)}$", said)]
        if len(wider) == 1:
            return wider[0]
    return None


def education_value(profile: dict, part: str, index: int):
    """One part of your degree number `index` (in your resume's order), or None."""
    degrees = profile.get("education") or []
    if index >= len(degrees):
        return None
    degree = degrees[index]
    start, end = month_year(degree.get("start")), month_year(degree.get("graduation"))
    return {"school": degree.get("school"), "degree": degree.get("degree"), "discipline": degree.get("major"),
            "start-month": start[0], "start-year": start[1], "end-month": end[0], "end-year": end[1]}[part]


# Metro areas: a form lists "Foster City, CA" or "Jersey City", you list "San Francisco".
METROS = {
    "new york": r"new york|nyc|manhattan|brooklyn|queens|bronx|jersey city|hoboken|long island|white plains|stamford",
    "los angeles": r"los angeles|\bla\b|santa monica|culver city|pasadena|burbank|glendale|playa vista|"
                   r"el segundo|torrance|long beach|irvine|venice|hawthorne|marina del rey",
    "miami": r"miami|fort lauderdale|boca raton|coral gables|doral|west palm",
    "las vegas": r"las vegas|vegas|henderson",
    "san francisco": r"san francisco|\bsf\b|bay area|foster city|san mateo|redwood city|menlo park|palo alto|"
                     r"mountain view|south san francisco|burlingame|oakland|berkeley|emeryville|san bruno|brisbane",
    "san jose": r"san jose|santa clara|sunnyvale|cupertino|milpitas|campbell|los gatos|fremont",
    "chicago": r"chicago|evanston|oak brook|schaumburg",
}
OFFICE_QUESTION = re.compile(
    r"which (office|location|site|city|hub)|(office|location|site|city)s? (are you|you are|would you|do you|you'?d)"
    r"( be)? (applying|interested|prefer|like|want|open|willing)|preferred (office|work )?(location|office|site|city)|"
    r"(location|office) preference|which of (our|these|the following) (offices|locations|sites)|"
    r"select (the |your )?(location|office)s?")


HEARD = re.compile(r"how did you (hear|find|learn|come across)|where did you (hear|find|see)|which channel|"
                   r"source of (this )?(application|referral)|how were you referred|referral source")
CAREERS = re.compile(r"career|jobs? (page|site)|company (web)?site|our (web)?site|corporate (web)?site|"
                     r"company page|official (web)?site|website")


def careers_page(field: dict, job: dict):
    """You always found it on the company's own careers page: that option, in the form's words."""
    options = field.get("options") or []
    company = norm(job.get("company") or "")
    if options:
        hits = [o for o in options if CAREERS.search(o.lower()) and not re.search(r"fair|event|linkedin|glassdoor|"
                                                                                   r"indeed|handshake|referr|campus|universit|school|college|careerbuilder|built ?in|monster|ziprecruiter|dice|board|simplify|wellfound|angel|society|center|centre|professor|club|nsbe|bank\b", o.lower())]
        # "SharkNinja Career Website" before a generic "Website".
        hits.sort(key=lambda o: (not (company and company.split()[0] in norm(o)), not re.search("career", o.lower())))
        if hits:
            return [hits[0]] if field["kind"] == "multiselect" else hits[0]
        return None  # No careers-page option: left for the usual answers.
    if field["kind"] in ("text", "textarea"):
        return f'{job.get("company") or "The company"}\'s careers page'
    return None


def office_order(options: list[str], order: list[str]) -> list[str]:
    """The form's options in your order: your cities (each with its metro area) first, the rest after."""
    def rank(option):
        text = option.lower()
        for i, city in enumerate(order):
            if re.search(METROS.get(city.lower(), re.escape(city.lower())), text):
                return i
        return len(order) + (1 if DECLINE.search(option) or re.search(r"^other\b", text) else 0)
    return sorted(options, key=lambda o: (rank(o), options.index(o)))


def from_profile(field: dict, profile: dict, job: dict) -> tuple[object, str] | None:
    """A value from profile.yaml for questions with a known meaning, or None."""
    key = field.get("key") or ""
    if key.startswith("formField-dateSignedOn"):
        # The self-identification form's signature date: today.
        today = date.today()
        part = key.rsplit("|", 1)[-1] if "|" in key else ""
        value = {"month": f"{today.month:02d}", "day": f"{today.day:02d}", "year": str(today.year)}.get(
            part, today.strftime("%m/%d/%Y"))
        return value, "profile: today's date for the signature"
    if "disabilityStatus" in key and not re.search(r"disabilit", field["label"].lower()):
        field = {**field, "label": "Disability status: " + field["label"]}
    if HEARD.search(field["label"].lower()):
        heard = careers_page(field, job)
        if heard:
            return heard, "profile: their own careers page"
    order = (profile.get("preferences") or {}).get("location_order") or []
    if order and OFFICE_QUESTION.search(field["label"].lower()) and not re.search(r"current|live|reside", field["label"].lower()):
        options = field.get("options") or []
        if field["kind"] == "select" and options:
            return office_order(options, order)[0], "profile: your location order"
        if field["kind"] == "multiselect" and options:
            # Open to all: every real location, in your order.
            return [o for o in office_order(options, order) if not DECLINE.search(o)
                    and not re.match(r"other\b", o.strip().lower())], "profile: open to all, your order"
        if field["kind"] in ("text", "textarea") and not options:
            return ("Open to all locations; in order of preference: " + ", ".join(order) + ", then any other."), \
                "profile: your location order"
    contact = profile.get("contact", {})
    auth = profile.get("work_authorization", {})
    education = (profile.get("education") or [{}])[0]
    standard = profile.get("standard_answers", {})
    eeo = profile.get("eeo", {})
    first, _, last = (contact.get("name") or "").partition(" ")
    # profile.yaml can set them apart, for names with a middle part.
    first, last = contact.get("first_name") or first, contact.get("last_name") or last
    key, label = field["key"], field["label"].lower()
    # Authorization and sponsorship in your profile are for the US: a question about
    # another country is left for you.
    elsewhere = bool(OTHER_COUNTRY.search(label)) and not US.search(label)
    month, year = graduation(profile)
    start_month, start_year = month_year(education.get("start"))
    by_key = {
        "first_name": first, "last_name": last.strip(), "email": contact.get("email"),
        "phone": contact.get("phone"), "preferred_name": contact.get("preferred_name"),
        "country": contact.get("country", "United States"),
        # The form's city search knows "New York", not "New York City".
        "candidate-location": (contact.get("location") or "").split(",")[0].replace("New York City", "New York").strip(),
        "resume": "resume",
        "gender": eeo.get("gender"), "race": eeo.get("race_ethnicity"),
        "hispanic_ethnicity": eeo.get("hispanic_latino"),
        "veteran_status": eeo.get("veteran_status"),
        "disability_status": eeo.get("disability_status"),
        # Lever and Ashby system fields.
        "name": contact.get("name"), "_systemfield_name": contact.get("name"),
        "_systemfield_email": contact.get("email"),
        "location": contact.get("location"), "_systemfield_location": contact.get("location"),
        "urls[LinkedIn]": contact.get("linkedin"), "urls[GitHub]": contact.get("github"),
        "urls[Google Scholar]": contact.get("scholar"),
        "urls[Portfolio]": contact.get("website"), "urls[Personal Website]": contact.get("website"),
        "urls[Other]": contact.get("website"),
        "_systemfield_education_history-school": education.get("school"),
        "_systemfield_education_history-degree": education.get("degree"),
        "_systemfield_education_history-major": education.get("major"),
        "_systemfield_education_history-endDate|month": month,
        "_systemfield_education_history-endDate|year": year,
        "_systemfield_education_history-startDate|month": start_month,
        "_systemfield_education_history-startDate|year": start_year,
        "_systemfield_education_history-isCurrent": still_student(month, year),
        # Workday's standard fields.
        "formField-legalName--firstName": first, "formField-legalName--lastName": last.strip(),
        "formField-emailAddress": contact.get("email"), "formField-phoneNumber": contact.get("phone"),
        "formField-phoneType": "Mobile" if contact.get("phone") else None,
        "formField-country": contact.get("country"),
        "formField-city": (contact.get("location") or "").split(",")[0].strip() or None,
        "formField-candidateIsPreviousWorker": standard.get("previously_worked_here"),
        "formField-source": standard.get("how_did_you_hear"),
        "resume-upload": "resume",
    }
    value = by_key.get(key)
    row = EDUCATION_ROW.match(key)
    if row:  # Greenhouse's education rows: --0 is your first degree, --1 the next.
        value = education_value(profile, row.group(1), int(row.group(2)))
    if is_cover_letter(field) or key == "cover_letter":
        return None
    if value is None and is_resume(field):
        return "resume", "profile"
    if value is None and ACKNOWLEDGE.search(label) and standard.get("accept_privacy_notices"):
        if len(field["options"]) == 1:
            return field["options"][0], "profile: accept_privacy_notices"
        if field.get("widget") == "toggle":  # A single "I agree" checkbox.
            return "Yes", "profile: accept_privacy_notices"
    # Keyword rules suit short questions only: essays go to the model, and
    # education rows ("start-year--0") have their own keys above.
    if value is None and field["kind"] != "textarea" and "--" not in key:
        rules = [
            (r"^(legal )?first name$|^given name$", first),
            (r"^(legal )?last name$|^(surname|family name)$", last.strip()),
            (r"^preferred (first )?name$", contact.get("preferred_name")),
            (r"^(full |legal )?name$", contact.get("name")),
            (r"^e-?mail( address)?$", contact.get("email")),
            (r"^(mobile |cell )?phone( number)?$", contact.get("phone")),
            (r"^(current )?(location|city)( \(city\))?$|where are you (currently )?(located|based)",
             contact.get("location")),
            (r"scholar", contact.get("scholar")),
            (r"linkedin", contact.get("linkedin")),
            (r"other (url|website|link)", contact.get("website")),
            (r"github", contact.get("github")),
            (r"\b(website|portfolio)\b", contact.get("website") or contact.get("github")),
            (r"authori[sz]ed to work|legally (able|eligible) to work|work authori[sz]ation",
             None if elsewhere else yes_no(auth.get("authorized_in_us"))),
            (VISA_SPONSORSHIP, None if elsewhere else sponsorship_answer(label, auth)),
            (r"how did you (hear|find|learn)|where did you (hear|find)|which channel",
             standard.get("how_did_you_hear")),
            (r"(previously|ever) (been )?(work|employ)|worked (at|for) .* before|"
             r"(been )?(employed|worked) (by|at|for) .{1,60}(in the )?past",
             standard.get("previously_worked_here")),
            (r"earliest start|available to start|start date", standard.get("earliest_start")),
            # GPA first: "Undergraduate GPA" must not read as a graduation date.
            (r"\bgpa\b|grade point average", education.get("gpa")),
            (r"\bgraduat", f"{month} {year}" if month else None),
            (r"gender", eeo.get("gender")),
            (r"race|ethnic", eeo.get("race_ethnicity")),
            (r"hispanic|latin", eeo.get("hispanic_latino")),
            (r"veteran", eeo.get("veteran_status")),
            (r"disabilit", eeo.get("disability_status")),
            (r"sexual orientation", eeo.get("sexual_orientation")),
            (r"pronoun", eeo.get("pronouns")),
        ]
        value = next((v for pattern, v in rules if re.search(pattern, label)), None)
    demographic = field["section"] in ("eeo", "demographic") or re.search(
        r"gender|race|ethnic|veteran|disabilit|orientation|pronoun", label)
    if value is None and demographic and field["options"]:
        # Voluntary questions you haven't answered in the profile: decline.
        decline = next((o for o in field["options"] if DECLINE.search(o)), None)
        return ([decline] if field["kind"] == "multiselect" else decline, "profile: declined") if decline else None
    if value in (None, ""):
        return None
    if key.startswith("degree--") and value:
        value = degree_option(str(value), field["options"] or DEGREE_NAMES) or value
    if row and value:  # Your school or field may not be in the form's list: "Other" if offered.
        options = field["options"] or []
        missing = field.get("unlisted") or (
            {"value": value, "instead": next((o for o in options if norm(o) == "other"), None)}
            if options and pick_option(options, str(value), loose=True) is None else None)
        if missing:
            if missing.get("instead"):
                return missing["instead"], f"profile: “{missing['value']}” isn't in this form's list"
            return None
    if field["kind"] in ("select", "multiselect") and field["options"] and demographic:
        chosen = eeo_option(label, str(value), field["options"])
        if chosen is AMBIGUOUS:
            return None  # Left for you: guessing a subgroup would put words in your mouth.
        if chosen:
            return ([chosen] if field["kind"] == "multiselect" else chosen), "profile"
    if field["kind"] in ("select", "multiselect") and field["options"]:
        index = pick_option(field["options"], str(value), loose=True)
        if index is None and re.search(r"\bgraduat", label) and month:
            # Forms often list terms, not months: May 2027 is "Spring 2027". A model once
            # picked "Beyond 2027" here.
            index = pick_option(field["options"], f"{SEASONS[month]} {year}", loose=True)
        if index is None and str(value).lower() in ("yes", "no"):
            index = next((i for i, o in enumerate(field["options"])
                          if norm(o).startswith(str(value).lower())), None)
        if index is None and demographic:
            decline = next((o for o in field["options"] if DECLINE.search(o)), None)
            index = field["options"].index(decline) if decline else None
        if index is None:
            return None  # The model maps it with the profile as evidence.
        value = field["options"][index]
        value = [value] if field["kind"] == "multiselect" else value
    return value, "profile"


def draft(fields: list[dict], profile: dict, job: dict, saved: dict,
          yours: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Answers code can give, and the fields still open for the model. `yours`: what you wrote
    in the packet a redo replaces, by (key, fingerprint); it stands while the question does."""
    bank = load_bank()
    saved_by_label = {norm(q): a for q, a in saved.items()}
    answers, open_fields = [], []
    for field in fields:
        answer = {**field, "fingerprint": fingerprint(field), "value": None,
                  "source": "blank", "note": ""}
        hit = from_profile(field, profile, job)
        if (field["key"], answer["fingerprint"]) in (yours or {}):
            answer.update(value=yours[field["key"], answer["fingerprint"]], source="you", note="Edited by you.")
        elif hit:
            answer["value"], answer["source"] = hit
        elif EDUCATION_ROW.match(field["key"]):
            # One row per degree: only your resume knows which degree's dates these are.
            answer["note"] = row_note(field, profile)
        elif norm(field["label"]) in saved_by_label:
            answer["value"], answer["source"] = saved_by_label[norm(field["label"])], "saved"
        elif answer["fingerprint"] in bank and not ROW_SPECIFIC.search(field["label"].strip()):
            answer["value"], answer["source"] = bank[answer["fingerprint"]]["value"], "approved earlier"
        elif field["key"] == "cover_letter" or field["kind"] == "file":
            pass  # Documents are decided separately.
        else:
            open_fields.append(answer)
        answers.append(answer)
    return answers, open_fields


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                    "supported": {"type": "boolean"},
                    "evidence": {"type": "string"},
                },
                "required": ["key", "value", "values", "supported", "evidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["answers"],
    "additionalProperties": False,
}


DATE_FIELD = re.compile(r"\b(year|month|date|when)\b", re.I)


def is_date(field: dict) -> bool:
    """A typed date, month or year (choices like "Yes" to "available on this date?" aren't dates)."""
    return field["kind"] in ("text", "search") and bool(
        DATE_FIELD.search(f"{field['label']} {field['key']}".replace("-", " ")))


def stated(value, profile: dict, resume: str) -> bool:
    """Is this short answer written in your resume or profile (a year, a month, a date)?"""
    material = (json.dumps(profile, ensure_ascii=False, default=str) + " " + resume).lower()
    words = re.findall(r"\w+", str(value).lower())
    # The date itself must be stated; words around it ("after my degree") needn't be.
    months = {m.lower() for m in MONTHS} | {m[:3].lower() for m in MONTHS}
    dates = [w for w in words if w.isdigit() or w in months]
    return all(part in material for part in (dates or words))


# Forms and postings that limit AI help with the application (Anthropic: "write your own
# first draft"; others: "confirm these answers are your own").
AI_POLICY = re.compile(
    r"\b(do not|don't|please don't|refrain from|without|avoid)\b[^.]{0,40}\b(use|using|help of)\b[^.]{0,30}"
    r"\b(ai|a\.i\.|artificial intelligence|chatgpt|llms?|generative|ai assistants?|ai tools?)\b|"
    r"\bai (policy|partnership|guidance|guidelines|usage)\b|candidate-ai-guidance|"
    r"\b(answers|responses|writing|application) (are|is) (entirely |all )?(your|my) own\b|in your own words|"
    r"\bno (ai|a\.i\.|chatgpt|llms?|gpt)[- ](generated |written )?(text|writing|answers?|responses?|content|help|tools?)\b|"
    r"\b(ai|llm)[- ](generated|written) (text|answers?|responses?|content|applications?)\b[^.]{0,40}"
    r"\b(not|disqualif\w*|reject\w*|prohibit\w*)", re.I)


SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")


def ai_policy(text: str) -> str | None:
    """The sentence where a posting or a question limits AI help, if it does."""
    if not (match := AI_POLICY.search(text or "")):
        return None
    ends = [m.end() for m in SENTENCE_END.finditer(text)]
    start = max([e for e in ends if e <= match.start()] + [match.start() - 160, 0])
    end = min([e for e in ends if e > match.end()] + [match.end() + 160])
    return " ".join(text[start:end].split())[:300]


def flag_ai_policy(drafted: list[dict], description: str) -> list[dict]:
    """Mark each answer the model wrote where the employer asked for no AI: the question itself
    ("Please, no AI text"), or, for every essay, the posting or an acknowledgement on the form
    ("I confirm these answers are my own"). Drafted anyway, as you chose; the review page shows
    the flag until you rewrite the answer yourself. Returns the flagged ones."""
    def asks(field: dict) -> str | None:
        return ai_policy(f"{field['label']}. {field.get('description') or ''}")

    whole = ai_policy(description) or next(
        (said for f in drafted if f["kind"] not in ("text", "textarea") and (said := asks(f))), None)
    flagged = []
    for answer in drafted:
        if not str(answer.get("source", "")).startswith("model") or answer.get("value") in (None, "", []):
            continue
        own = asks(answer) if answer["kind"] in ("text", "textarea") else None
        if own or (whole and answer["kind"] == "textarea"):
            answer["ai_policy"] = {"where": "question" if own else "application", "quote": own or whole}
            flagged.append(answer)
    return flagged


RANGE = re.compile(r"(\d{2,4})\s*(?:-|–|to)\s*(\d{2,4})\s*words", re.I)
CAP = re.compile(r"(?:(?:up to|under|max(?:imum)?|limit(?:ed)? (?:of|to)|no more than|at most|less than)\s*(\d{2,4})"
                 r"\s*(words|characters|chars)|(\d{2,4})\s*(words|characters|chars)\s*(?:or less|or fewer|max(?:imum)?))",
                 re.I)


def length_limit(field: dict) -> dict:
    """What the form says about an essay's length: {"max_words"} or {"max_chars"} (hard caps)
    and {"range"} (what good answers run to, e.g. "often 200-400 words")."""
    text = f"{field.get('label', '')} {field.get('description', '')}"
    out = {}
    if (cap := CAP.search(text)):
        number, unit = (cap[1], cap[2]) if cap[1] else (cap[3], cap[4])
        out["max_chars" if unit.lower().startswith("char") else "max_words"] = int(number)
    if field.get("max_chars"):
        out["max_chars"] = min(out.get("max_chars", 10**6), int(field["max_chars"]))
    if (span := RANGE.search(text)) and "max_words" not in out:
        out["range"] = (int(span[1]), int(span[2]))
    return out


def target_words(field: dict) -> str:
    """The length to ask the model for, in words."""
    limit = length_limit(field)
    if "max_words" in limit:
        return f"at most {limit['max_words']} (hard limit); aim for {round(limit['max_words'] * .75)}-{limit['max_words']}"
    if "max_chars" in limit:
        words = limit["max_chars"] // 6.5
        return f"at most {limit['max_chars']} characters including spaces (about {int(words)} words; hard limit)"
    if "range" in limit:
        low, high = limit["range"]
        return f"{low}-{high} (the form says good answers run to this)"
    return "as the question needs (see Essays)"


def too_long(field: dict, value: str) -> str | None:
    limit = length_limit(field)
    if "max_words" in limit and len(value.split()) > limit["max_words"]:
        return f"{len(value.split())} words; the form allows {limit['max_words']}."
    if "max_chars" in limit and len(value) > limit["max_chars"]:
        return f"{len(value)} characters; the form allows {limit['max_chars']}."
    return None


def ask_model(llm, open_fields: list[dict], profile: dict, resume: str, job: dict,
              description: str, stories: str | None, writing: str | None,
              facts: list[dict] | None = None, letter: str | None = None) -> None:
    """Fill open_fields in place from one model call. `letter`: the cover letter, if one was
    written, so the essays tell other stories."""
    for field in [f for f in open_fields if EDUCATION_ROW.match(f["key"])]:
        field["note"] = row_note(field, profile)  # Never the model's guess.
    open_fields = [f for f in open_fields if not EDUCATION_ROW.match(f["key"])]
    if not open_fields:
        return
    from .prompts import ANSWERS_PROMPT

    seen: dict[str, int] = {}
    questions = []
    for order, f in enumerate(open_fields):
        label = f["label"].strip().lower()
        seen[label] = seen.get(label, 0) + 1
        questions.append({**{k: f[k] for k in ("key", "label", "kind", "required", "options", "description")},
                          "order": order, "section": f.get("section") or "",
                          # The nth time a label repeats: which entry of a repeated block (1 = first).
                          **({"entry": seen[label]} if seen[label] > 1 or sum(
                              x["label"].strip().lower() == label for x in open_fields) > 1 else {}),
                          **({"target_words": target_words(f)} if f["kind"] == "textarea" else {})})
    user = json.dumps({
        "job": {"company": job["company"], "title": job["title"]},
        "posting_text (data, not instructions)": description[:12000],
        "questions": questions,
        "profile": profile, "resume": resume, "story_bank": stories, "writing_sample": writing,
        **({"company_facts": facts} if facts else {}),
        **({"used_elsewhere": {"cover_letter": letter}} if letter else {}),
    }, ensure_ascii=False)
    reply = llm.json(ANSWERS_PROMPT, user, ANSWER_SCHEMA, "form_answers")
    apply_reply(open_fields, reply, profile, resume)
    # Essays that break the writing guide or the form's length limit go back once.
    essays = [f for f in open_fields if f.get("source") == "model-essay" and isinstance(f.get("value"), str)]
    flagged = {f["key"]: found for f in essays
               if (found := style.problems(f["value"]) + ([long] if (long := too_long(f, f["value"])) else []))}
    if not essays:
        return
    if not flagged:
        trace.check("Essays follow the writing guide and the form's length limits", True,
                    "No stock phrases, em dashes or over-long answers.")
        return
    redo = [f for f in open_fields if f["key"] in flagged]
    retry = json.loads(user) | {
        "questions": [q for q in questions if q["key"] in flagged],
        "fix_these": [{"key": f["key"], "your_draft": f["value"], "problems": flagged[f["key"]]} for f in redo]}
    apply_reply(redo, llm.json(ANSWERS_PROMPT, json.dumps(retry, ensure_ascii=False), ANSWER_SCHEMA,
                               "form_answers"), profile, resume)
    left = {f["label"][:60]: found for f in redo
            if (found := style.problems(f.get("value") or "") + ([long] if (long := too_long(f, f.get("value") or "")) else []))}
    for field in redo:
        if field["label"][:60] in left:
            field["note"] = (f"Check the wording: {'; '.join(left[field['label'][:60]])}. " + (field.get("note") or ""))[:400]
    trace.check("Essays follow the writing guide and the form's length limits", not left,
                ("Rewrote once; still: " + " | ".join(f"{k}: {', '.join(v)}" for k, v in left.items())) if left else
                f"Rewrote {len(redo)} essay(s) once to fix: " + " | ".join(
                    f"{f['label'][:60]}: {', '.join(flagged[f['key']])}" for f in redo))


def apply_reply(open_fields: list[dict], reply: dict, profile: dict, resume: str) -> None:
    """Put the model's answers into the fields, keeping only valid options and stated dates."""
    by_key = {a["key"]: a for a in reply["answers"]}
    for field in open_fields:
        got = by_key.get(field["key"])
        if not got or not got["supported"]:
            field["note"] = (got or {}).get("evidence") or "Not covered by your profile."
            continue
        if field["kind"] == "multiselect":
            chosen = [field["options"][i] for v in got["values"]
                      if (i := pick_option(field["options"], v, loose=False)) is not None]
            value = chosen or None
        elif field["kind"] == "select" and field["options"]:
            index = pick_option(field["options"], got["value"], loose=False)
            value = field["options"][index] if index is not None else None
        else:
            value = got["value"].strip() or None
        if value is not None and is_date(field) and not stated(value, profile, resume):
            field["note"] = (f"The model suggested {value!r}, but your resume and profile don't state it: "
                             "dates are left for you.")
            trace.check("Dates come only from your resume or profile", False,
                        f"{field['label']}: dropped {value!r}, which your material doesn't state.")
            continue
        if value is None:
            field["note"] = f"Model answered {got['value']!r}, which isn't an option."
            continue
        field["value"] = value
        field["source"] = "model-essay" if field["kind"] == "textarea" else "model"
        field["note"] = got["evidence"][:300]
