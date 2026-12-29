"""What every application system's filler shares: option matching, standard
widgets, and waiting for the result after submit.

Each system (greenhouse.py, lever.py, ashby.py) describes its form as fields:
    {"key", "label", "kind", "required", "options", "section", "description",
     "widget"?}
kind is text | textarea | file | select | multiselect | search (typed into,
then a suggestion is picked). widget says how a choice is shown when it isn't
the system's default: native (<select>), radio, checkbox, yesno, combobox.
"""

import re
import time

CONFIRMED = re.compile(
    r"thank you for (applying|your application|your interest)|thanks for applying|"
    r"application (was |has been )?(successfully )?(submitted|received)|"
    r"we('ve| have) received your application|your application (is|was) (in|complete)", re.I)
SECURITY_CODE = re.compile(r"security code|verification code|confirm you'?re a human", re.I)
LIMIT_REACHED = re.compile(r"(reached|exceeded) (the |your )?(maximum|application limit|limit)", re.I)
CHALLENGE_FRAME = re.compile(r"recaptcha.*bframe|hcaptcha.*(challenge|frame=challenge)|challenges\.cloudflare")


class Closed(Exception):
    """The posting no longer exists or no longer takes applications."""


class FillError(Exception):
    def __init__(self, key: str, label: str, problem: str, options: list[str] | None = None):
        super().__init__(f"{label or key}: {problem}")
        self.key, self.label, self.problem = key, label, problem
        self.options = options or []  # The site's real choices, when known, for you to pick from.


def clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return re.sub(r"\s*[*✱]\s*$", "", text).strip()


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9+]+", " ", (text or "").lower()).strip()


DEGREE_LEVELS = [  # (your degree as resumes write it, the word forms use, fuller names to prefer)
    (r"^(ms|m s|msc|m sc|mse|meng|m eng|ma|m a|mtech|m tech|master)", "Master",
     ["master of science", "master s degree", "masters degree", "master s", "masters"]),
    (r"^(bs|b s|bsc|b sc|be|b e|btech|b tech|ba|b a|beng|b eng|bachelor)", "Bachelor",
     ["bachelor of technology", "bachelor of engineering", "bachelor of science", "bachelor s degree",
      "bachelors degree", "bachelor s", "bachelors"]),
    (r"^(phd|ph d|doctor)", "Doctor", ["doctor of philosophy", "phd", "ph d", "doctorate"]),
]


def degree_level(wanted: str) -> tuple[str, list[str]] | None:
    """"MS" → ("Master", fuller names): forms list "Master's Degree", resumes say "MS"."""
    said = norm(wanted)
    for pattern, word, names in DEGREE_LEVELS:
        if re.match(pattern + r"\b", said):
            return word, names
    return None


def degree_option(options: list[str], wanted: str) -> int | None:
    """The form's option for your degree's level, preferring the fullest matching name."""
    level = degree_level(wanted)
    if not level:
        return None
    texts = [norm(o) for o in options]
    for name in level[1]:
        hits = [i for i, t in enumerate(texts) if t.startswith(name)]
        if hits:
            return min(hits, key=lambda i: len(texts[i]))
    return None


def pick_option(options: list[str], wanted: str, loose: bool) -> int | None:
    target = norm(wanted)
    texts = [norm(o) for o in options]
    for index, text in enumerate(texts):
        if text == target:
            return index
    if loose:  # Search fields: "New York" → "New York, New York, United States".
        # Several may fit ("United States" → "...of America", "...Minor Outlying
        # Islands"); the shortest adds the least, so it's the likeliest meaning.
        for test in (lambda t: t.startswith(target + " "),
                     lambda t: all(w in t.split() for w in target.split())):
            hits = [i for i, t in enumerate(texts) if test(t)]
            if hits:
                return min(hits, key=lambda i: len(texts[i]))
    return None


def unexpected(fields: list[dict], packet: dict) -> list[str]:
    """Differences between the live form's fields and what you approved. Any → don't submit."""
    approved = {a["key"]: a for a in packet["answers"]}
    problems = []
    for field in fields:
        answer = approved.get(field["key"])
        if answer is None:
            if field["required"]:
                problems.append(f"New required question: {field['label']}")
            continue
        if field["kind"] in ("select", "multiselect") and answer.get("options") and field["options"]:
            if set(map(norm, field["options"])) != set(map(norm, answer["options"])):
                problems.append(f"Options changed: {field['label']}")
    return problems


def answered(packet: dict) -> list[dict]:
    """Answers to fill, files first: some systems read the resume and pre-fill fields."""
    todo = [a for a in packet["answers"] if a.get("value") not in (None, "", [])]
    return sorted(todo, key=lambda a: a["kind"] != "file")


# ----- standard widgets -------------------------------------------------------

def text_value(value) -> str:
    """Text as a form field holds it: line breaks as \n (a browser's text box stores \r\n as \n)."""
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def same_text(shown: str, wanted) -> bool:
    return text_value(shown).strip() == text_value(wanted).strip()


def fill_all(page, packet: dict, files: dict, fill_field) -> None:
    """Fill every answer, then report every field that failed (one problem never leaves the rest
    of the form empty). Nothing is submitted while any failed."""
    failed = []
    for answer in answered(packet):
        try:
            fill_field(page, answer, answer["value"], files)
        except FillError as error:
            if error.problem == "not on the page" and not answer.get("required"):
                continue  # An optional question the live form no longer shows (e.g. a voluntary EEO one).
            failed.append(error)
    if len(failed) == 1:
        raise failed[0]
    if failed:
        raise FillError(failed[0].key, f"{len(failed)} fields",
                        "; ".join(f"“{e.label[:80]}”: {e.problem}" for e in failed))


def type_into(locator, value: str, field: dict) -> None:
    locator.scroll_into_view_if_needed(timeout=5000)
    text = text_value(value)
    if locator.get_attribute("type") == "number":  # A phone or count box that takes digits only.
        text = re.sub(r"[^0-9.]", "", text)
    locator.fill(text)
    locator.evaluate("el => el.dispatchEvent(new Event('blur', {bubbles: true}))")
    if not same_text(locator.input_value(), text):
        raise FillError(field["key"], field["label"], "value didn't stick")


def select_native(locator, value: str, field: dict) -> None:
    options = [clean(t) for t in locator.locator("option").all_inner_texts()]
    index = pick_option(options, value, loose=False)
    if index is None:
        raise FillError(field["key"], field["label"], f"no option {value!r}")
    locator.select_option(index=index)


def check_labeled(inputs, labels: list[str], values: list[str], field: dict, only=False) -> None:
    """Radios or checkboxes: check those whose label matches `values` (and, with
    only=True, uncheck the rest)."""
    wanted = set()
    for value in values:
        index = pick_option(labels, str(value), loose=False)
        if index is None:
            raise FillError(field["key"], field["label"], f"no choice labeled {value!r}")
        wanted.add(index)
    for index in range(len(labels)):
        box = inputs.nth(index)
        if index in wanted and not box.is_checked():
            click_choice(box)
        elif only and index not in wanted and box.is_checked():
            click_choice(box)
    got = {i for i in range(len(labels)) if inputs.nth(i).is_checked()}
    if not wanted <= got or (only and got != wanted):
        raise FillError(field["key"], field["label"], "choice didn't stick")


def click_choice(box) -> None:
    """Styled radios and checkboxes often hide the input; click its label then."""
    try:
        box.check(timeout=3000) if box.get_attribute("type") == "radio" else box.click(timeout=3000)
    except Exception:  # noqa: BLE001 - covered or invisible input.
        clicked = box.evaluate(
            "el => { const l = (el.labels && el.labels[0]) || el.closest('label');"
            " if (l) { l.click(); return true; } el.click(); return true; }")
        if not clicked:
            raise


def combobox(page, box, value: str, field: dict, loose: bool = True, wait: float = 6) -> str:
    """An ARIA combobox: type, wait for suggestions, click the matching one.

    Location fields often know "New York, NY, USA" but not "New York, USA", so a
    search that finds nothing is retried with just the part before the comma.
    """
    box.scroll_into_view_if_needed(timeout=5000)
    queries = [str(value)]
    if "," in str(value):
        queries.append(str(value).split(",")[0].strip())
    index, options, listbox = None, [], suggestions(page, box)
    for query in queries:
        box.click()
        box.fill("")
        box.press_sequentially(query[:40], delay=25)
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                options = [clean(o) for o in listbox.all_inner_texts()]
            except Exception:  # noqa: BLE001 - re-rendering.
                options = []
            index = pick_option(options, query, loose)
            if index is not None:
                break
            time.sleep(0.4)
        if index is not None:
            break
    if index is None:
        page.keyboard.press("Escape")
        raise FillError(field["key"], field["label"], f"no suggestion matching {value!r}")
    picked = options[index]
    listbox.nth(index).click()
    page.wait_for_timeout(300)
    return picked


def suggestions(page, box):
    controls = box.get_attribute("aria-controls") or box.get_attribute("aria-owns")
    if controls:
        return page.locator(f'[id="{controls}"] [role="option"]')
    return page.locator('[role="listbox"]:visible [role="option"], [role="option"]:visible')


# ----- after submit ------------------------------------------------------------

def wait_for_result(page, ask, *, before: str, done_url: tuple[str, ...] = (), errors: str = "",
                    resubmit=None, timeout: float = 45) -> dict:
    """Wait for a confirmation, handing codes and human checks to you.

    `ask(question)` returns your answer (the dashboard shows the question).
    `before` is the page's text just before submit was clicked.
    `resubmit()` clicks submit again after a code is entered.
    Returns {"status": "submitted" | "needs_you", "detail": ...}.
    """
    # Postings often say "Thank you for your interest" above the form itself, so only a
    # confirmation that wasn't on the page before submit was clicked counts.
    already = set(confirmations(before))
    deadline, asked = time.time() + timeout, 0.0
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        text = visible_text(page)
        new = [line for line in confirmations(text) if line not in already]
        if any(part in page.url for part in done_url) or new:
            return {"status": "submitted", "detail": (new or [page.url])[0]}
        if LIMIT_REACHED.search(text):
            return {"status": "needs_you", "limit": True,
                    "detail": f"The site says: {first_line(LIMIT_REACHED, text)}"}
        if (resubmit and SECURITY_CODE.search(text) and page.locator("input:visible").count()
                and time.time() - asked > 20):  # After a code, give the site time to check it before asking again.
            asked = time.time()
            code = ask("The site emailed you a security code for this application. "
                       "Enter it here.").strip()
            enter_code(page, code)
            resubmit()
            deadline = time.time() + timeout
            continue
        if challenge_visible(page):
            # Never solved or waited on: you apply yourself, with everything on the Apply yourself page.
            return {"status": "needs_you", "captcha": True,
                    "detail": "The site showed a CAPTCHA at submit, so Job Agent stopped. Apply yourself: "
                              "the Apply yourself page has the resume, letter and every answer to copy."}
        if errors:
            messages = [m.strip() for m in page.locator(errors).all_inner_texts() if m.strip()]
            if messages:
                return {"status": "needs_you",
                        "detail": "The form showed errors: " + "; ".join(messages[:5])}
    return {"status": "needs_you",
            "detail": "Clicked submit but saw no confirmation. Check your email or the site."}


def confirmations(text: str) -> list[str]:
    return [line.strip()[:200] for line in text.splitlines() if CONFIRMED.search(line)]


def enter_code(page, code: str) -> None:
    boxes = page.locator("input[id^='security-input']:visible")
    if boxes.count() > 1:
        for index, char in enumerate(code[: boxes.count()]):
            boxes.nth(index).fill(char)
    else:
        page.locator("input:visible").last.fill(code)


def challenge_visible(page) -> bool:
    for frame in page.frames:
        if CHALLENGE_FRAME.search(frame.url or ""):
            try:
                if frame.frame_element().is_visible():
                    box = frame.frame_element().bounding_box()
                    if box and box["width"] > 100 and box["height"] > 100:
                        return True
            except Exception:  # noqa: BLE001 - frame detached.
                continue
    return False


def visible_text(page) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:  # noqa: BLE001 - navigating.
        return ""


def first_line(pattern, text: str) -> str:
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()[:200]
    return ""
