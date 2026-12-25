"""What a job pays, read from the posting without a model: a site's own pay range when it gives one
(Lever), else the pay-transparency line most US postings now carry ("$40 - $50 per hour",
"$120,000—$150,000 USD"), else a list's salary note (zero2sudo).

A salary is {"min", "max", "currency", "period" (hour, year, month, week), "text" (as written)},
or None when nothing credible is found. Funding rounds, revenue and benefits amounts aren't pay:
amounts with "million"/"billion", and ones far outside the range for their period, are skipped.
"""

import re

CURRENCY = {"$": "USD", "US$": "USD", "USD": "USD", "CA$": "CAD", "CAD": "CAD", "C$": "CAD", "£": "GBP",
            "GBP": "GBP", "€": "EUR", "EUR": "EUR", "₹": "INR", "INR": "INR", "S$": "SGD", "SGD": "SGD"}
SYMBOL = {"USD": "$", "CAD": "CA$", "GBP": "£", "EUR": "€", "INR": "₹", "SGD": "S$"}
PERIOD = [(re.compile(r"\b(per|an|/|a)\s*(hour|hr)\b|\bhourly\b|/\s*h(ou)?r\b", re.I), "hour"),
          (re.compile(r"\b(per|a|/)\s*(year|yr|annum)\b|\bannual(ly)?\b|\byearly\b|\bper year\b|/\s*y(ea)?r\b", re.I), "year"),
          (re.compile(r"\b(per|a|/)\s*month\b|\bmonthly\b|/\s*mo\b", re.I), "month"),
          (re.compile(r"\b(per|a|/)\s*week\b|\bweekly\b|/\s*wk\b", re.I), "week")]
# What a plausible amount is, per period (in the currency's own units; INR is wide).
SANE = {"hour": (8, 400), "week": (300, 15000), "month": (1000, 60000), "year": (15000, 1500000)}
NEAR_PAY = re.compile(r"pay|salary|compensation|wage|rate|range|stipend|base|hourly|annual|USD", re.I)
NOT_PAY = re.compile(r"million|billion|trillion|\bbn\b|\bmm\b|raised|funding|revenue|valuation|in assets|industry|bonus pool|"
                     r"401|tuition|relocation|reimburse|stipend for|per diem", re.I)

MONEY = r"(?P<cur{n}>US\$|CA\$|C\$|S\$|\$|£|€|₹)?\s?(?P<num{n}>\d{{1,3}}(?:[,.]\d{{3}})+|\d+(?:\.\d+)?)\s?(?P<k{n}>[kK]\b)?\s?(?P<code{n}>USD|CAD|GBP|EUR|INR|SGD)?"
RANGE = re.compile(MONEY.format(n=1) + r"(?:\s*(?:-|–|—|to|and)\s*" + MONEY.format(n=2) + r")?")


def number(text: str, k: str | None) -> float:
    value = float(re.sub(r"[,](?=\d{3}\b)|[.](?=\d{3}\b)", "", text))
    return value * 1000 if k else value


def find(text: str, data: dict | None = None) -> dict | None:
    """The salary a posting states, or None."""
    structured = from_data(data or {})
    if structured:
        return structured
    best, best_rank = None, -1
    for match in RANGE.finditer(text or ""):
        cur = match["cur1"] or match["cur2"]
        code = match["code1"] or match["code2"]
        if not cur and not code:
            continue  # A bare number ("2027", "40 hours") isn't money.
        around = text[max(0, match.start() - 120):match.end() + 60]
        after = text[match.end():match.end() + 40]
        if NOT_PAY.search(text[max(0, match.start() - 18):match.end() + 14]):
            continue
        low = number(match["num1"], match["k1"])
        high = number(match["num2"], match["k2"] or match["k1"]) if match["num2"] else low
        if match["num2"] and not match["k2"] and match["k1"] and high > 1000:
            high = number(match["num2"], None)  # "$120k - 150,000"
        if high < low:
            low, high = high, low
        period = next((name for pattern, name in PERIOD if pattern.search(after)), None)
        period = period or next((name for pattern, name in PERIOD if pattern.search(around)), None)
        if not period:
            period = "hour" if high <= 400 else "year" if high >= 15000 else None
        if not period:
            continue
        sane = SANE[period]
        currency = CURRENCY.get(code or "") or CURRENCY.get(cur or "", "USD")
        if currency != "INR" and not (sane[0] <= low and high <= sane[1]):
            continue
        rank = (2 if NEAR_PAY.search(around) else 0) + (1 if match["num2"] else 0)
        if rank > best_rank:
            best_rank = rank
            best = {"min": low, "max": high, "currency": currency, "period": period,
                    "text": re.sub(r"\s+", " ", match.group(0)).strip()[:80]}
    return best


def from_data(data: dict) -> dict | None:
    """A pay range the job site gives as data: Lever's salaryRange."""
    pay = data.get("salaryRange") if isinstance(data, dict) else None
    if isinstance(pay, dict) and pay.get("min"):
        period = {"per-hour-wage": "hour", "per-year-salary": "year", "per-month-salary": "month",
                  "per-week-salary": "week"}.get(pay.get("interval", ""), "year")
        return {"min": float(pay["min"]), "max": float(pay.get("max") or pay["min"]),
                "currency": (pay.get("currency") or "USD").upper(), "period": period, "text": "from the posting"}
    return None


def short(salary: dict | None) -> str:
    """"$40–50/hr", "$120k–150k/yr", or ""."""
    if not salary:
        return ""
    sign = SYMBOL.get(salary.get("currency", "USD"), salary.get("currency", "") + " ")

    def amount(value: float) -> str:
        if value >= 10000:
            return f"{value / 1000:.0f}k"
        return f"{value:,.0f}" if value >= 100 or value == int(value) else f"{value:.2f}"

    low, high = salary["min"], salary["max"]
    span = amount(low) if low == high else f"{amount(low)}–{amount(high)}"
    unit = {"hour": "/hr", "year": "/yr", "month": "/mo", "week": "/wk"}[salary["period"]]
    return f"{sign}{span}{unit}"


def hourly(salary: dict | None) -> float | None:
    """The top of the range per hour (40 h weeks, 52 weeks), to sort by; USD-like currencies only."""
    if not salary:
        return None
    per = {"hour": 1, "week": 40, "month": 40 * 52 / 12, "year": 40 * 52}[salary["period"]]
    return salary["max"] / per
