"""
AC Data Analytics Ltd — Company Check API
=========================================
Powers the free "what does my company need to do?" check on
acdata-analytics.co.uk. Give it a Companies House number; it returns the
company's statutory deadlines, directors' identity verification status, an
estimate of its Corporation Tax dates, and whether we could find it on the
ICO register of data protection fee payers.

Everything comes from public registers. Nothing about the person asking is
stored: no logs of who checked what, and the only cache is an in-memory copy
of the public result for an hour, to stay inside Companies House rate limits.

The old company/officer search endpoints (the RapidAPI product) were retired
on 2026-10-31. Officer search in particular returned personal data about
individuals for no purpose we could justify.

Env:
  CH_API_KEY      Companies House REST API key (required)
  ICO_INDEX_URL   where to fetch the ICO index (default: this repo's release)
  ICO_INDEX_PATH  local index file, used instead of the URL if present
"""

import asyncio
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import logging

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from ico_index import Index

CH_BASE = "https://api.company-information.service.gov.uk"
CH_TIMEOUT = 15.0
CH_API_KEY = os.environ.get("CH_API_KEY", "")
ICO_INDEX_URL = os.environ.get(
    "ICO_INDEX_URL",
    "https://github.com/acdata-analytics/acdata-api/releases/download/ico-index/ico_index.bin")
ICO_INDEX_PATH = os.environ.get("ICO_INDEX_PATH", "")
SITE = "https://acdata-analytics.co.uk"

DISCLAIMER = ("Built from public Companies House and ICO data. It is general "
              "information, not legal, tax or accounting advice. Always confirm "
              "with Companies House, HMRC or the ICO before acting on it.")

app = FastAPI(title="AC Data Analytics — Company Check API", version="2.0.0",
              docs_url="/docs", redoc_url=None)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"],
                   allow_headers=["*"])

ico = None          # Index, loaded at startup and refreshed daily
_cache = {}         # company number -> (expires_at, result)


# ── ICO index ───────────────────────────────────────────────────────────────

async def _load_ico():
    global ico
    try:
        if ICO_INDEX_PATH and os.path.exists(ICO_INDEX_PATH):
            blob = open(ICO_INDEX_PATH, "rb").read()
        else:
            async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
                r = await c.get(ICO_INDEX_URL)
                r.raise_for_status()
                blob = r.content
        ico = Index.from_bytes(blob)
        print(f"ICO index loaded: register of {ico.built}, {ico.live:,} live entries")
    except Exception as e:
        # The check still works without it; the ICO item says it is unavailable.
        print(f"WARNING: ICO index not loaded ({e})")


async def _refresh_ico_daily():
    while True:
        await asyncio.sleep(24 * 3600)
        await _load_ico()


@app.on_event("startup")
async def startup():
    # Access logs would record every company number checked, which the site
    # promises we don't keep.
    logging.getLogger("uvicorn.access").disabled = True
    if not CH_API_KEY:
        print("WARNING: CH_API_KEY not set — checks will fail.")
    await _load_ico()
    asyncio.create_task(_refresh_ico_daily())


# ── Helpers ─────────────────────────────────────────────────────────────────

async def _ch_get(client, path, params=None):
    r = await client.get(f"{CH_BASE}{path}", params=params)
    if r.status_code == 404:
        return None
    if r.status_code == 429:
        raise HTTPException(503, "Companies House is busy — try again in a minute.")
    r.raise_for_status()
    return r.json()


def _d(s):
    return date.fromisoformat(s) if s else None


def _long(d):
    return f"{d.day} {d:%B %Y}"


def _add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


def _item(key, title, status, detail, due=None, guide=None):
    # status: overdue | due_soon | todo | ok | info | unknown
    return {"key": key, "title": title, "status": status, "detail": detail,
            "due": due.isoformat() if due else None,
            "guide": f"{SITE}/guides/{guide}.html" if guide else None}


def _deadline_status(due, overdue, today):
    if overdue or (due and due < today):
        return "overdue"
    if due and (due - today).days <= 60:
        return "due_soon"
    return "todo"


def normalise_number(raw):
    n = re.sub(r"\s", "", (raw or "")).upper()
    if n.isdigit() and len(n) < 8:
        n = n.zfill(8)
    if not re.fullmatch(r"[A-Z0-9]{8}", n):
        raise HTTPException(400, "A company number is 8 characters, e.g. 01234567 or SC123456.")
    return n


# ── The checks ──────────────────────────────────────────────────────────────

def check_accounts(p, today):
    acc = p.get("accounts") or {}
    nxt = acc.get("next_accounts") or {}
    due = _d(nxt.get("due_on") or acc.get("next_due"))
    if not due:
        return _item("accounts", "Annual accounts", "info",
                     "Companies House shows no accounts due for this company.")
    end = _d(nxt.get("period_end_on"))
    last = (acc.get("last_accounts") or {}).get("type")
    detail = (f"Accounts for the period ending {_long(end)} must reach Companies House "
              f"by {_long(due)}. For a private company, late filing penalties start at "
              f"£150 and rise to £1,500.")
    if last == "dormant" or not acc.get("last_accounts", {}).get("made_up_to"):
        detail += (" If the company had no income or spending in that period, it can "
                   "usually file free dormant accounts online.")
    return _item("accounts", "Annual accounts to Companies House",
                 _deadline_status(due, nxt.get("overdue") or acc.get("overdue"), today),
                 detail, due, "dormant-company-accounts")


def check_confirmation(p, today):
    cs = p.get("confirmation_statement") or {}
    due = _d(cs.get("next_due"))
    if not due:
        return None
    return _item("confirmation", "Confirmation statement",
                 _deadline_status(due, cs.get("overdue"), today),
                 f"Confirm your company details with Companies House by {_long(due)} "
                 f"(£50 online). It's needed even if nothing has changed.", due)


def check_corporation_tax(p, today):
    """HMRC dates are not public, so these are estimates from the accounting
    period. A period of account longer than 12 months (common for a new
    company) is split into two Corporation Tax periods, each with its own
    return and payment date; both returns are due 12 months after the end of
    the period of account."""
    nxt = ((p.get("accounts") or {}).get("next_accounts")) or {}
    start, end = _d(nxt.get("period_start_on")), _d(nxt.get("period_end_on"))
    if not (start and end):
        return []
    periods = []
    s = start
    while s <= end:
        e = min(_add_months(s, 12) - timedelta(days=1), end)
        periods.append((s, e))
        s = e + timedelta(days=1)
    return_due = _add_months(end, 12)
    items = []
    for i, (s, e) in enumerate(periods):
        pay_due = _add_months(e, 9) + timedelta(days=1)
        items.append(_item(
            f"ct600_{i}", f"Company Tax Return (CT600), {s:%d %b %Y} – {e:%d %b %Y}",
            _deadline_status(return_due, False, today),
            f"Estimated: return due {_long(return_due)}; any tax due {_long(pay_due)} (most small "
            f"companies; large ones pay in instalments). "
            f"If HMRC has sent a 'notice to deliver a Company Tax Return', you must file "
            f"even with no profit, using commercial software — HMRC's free filing "
            f"service closed on 31 March 2026.",
            return_due, "company-tax-return-2026"))
    if len(periods) > 1:
        items[0]["detail"] += (" Your accounting period is longer than 12 months, so it "
                               "splits into two tax periods: expect two returns.")
    return items


def check_directors(officers):
    directors = [o for o in (officers or {}).get("items", [])
                 if o.get("officer_role") == "director" and not o.get("resigned_on")]
    if not directors:
        return None
    unverified = [o for o in directors if not o.get("identity_verification_details")]
    if not unverified:
        return _item("idv", "Directors' identity verification", "ok",
                     "Companies House shows every current director as identity-verified.")
    names = ", ".join(o.get("name", "?").title() for o in unverified)
    return _item("idv", "Directors' identity verification", "todo",
                 f"Companies House doesn't show verified identity for: {names}. Every "
                 f"director must verify their identity with Companies House. Directors "
                 f"appointed before 18 November 2025 must do it by the company's next "
                 f"confirmation statement, and the transition period ends in November "
                 f"2026. The confirmation statement can't be filed until every director "
                 f"has verified. It's free through GOV.UK One Login.")


def check_ico(p):
    if ico is None:
        return _item("ico", "ICO data protection fee", "unknown",
                     "The ICO register check is temporarily unavailable.",
                     guide="ico-data-protection-fee")
    pc = (p.get("registered_office_address") or {}).get("postal_code", "")
    result = ico.lookup(p.get("company_name"), pc)
    when = f"(ICO register of {_long(date.fromisoformat(ico.built))})"
    if result == "found":
        return _item("ico", "ICO data protection fee", "ok",
                     f"We found an ICO registration matching your company name and "
                     f"postcode {when}. Check it renews each year.",
                     guide="ico-data-protection-fee")
    if result == "name_only":
        return _item("ico", "ICO data protection fee", "info",
                     f"There's an ICO registration with your company's name but a "
                     f"different postcode {when}. It may be yours at another address, or "
                     f"another organisation. Search the ICO register to be sure.",
                     guide="ico-data-protection-fee")
    return _item("ico", "ICO data protection fee", "todo",
                 f"We couldn't find your company on the ICO register {when}. That doesn't "
                 f"prove you aren't registered — you may be listed under a trading name. "
                 f"Most companies that handle personal data (even a contact form or "
                 f"customer emails) must pay the fee: £52 a year, or £47 by direct "
                 f"debit, for most small companies. The ICO's free self-assessment "
                 f"tells you if you're exempt.", guide="ico-data-protection-fee")


# ── Routes ──────────────────────────────────────────────────────────────────

@app.get("/")
async def health():
    return {"status": "ok", "version": app.version,
            "ico_register": ico.built if ico else None,
            "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/check/{company_number}")
async def check(company_number: str):
    n = normalise_number(company_number)
    hit = _cache.get(n)
    if hit and hit[0] > time.time():
        return hit[1]

    async with httpx.AsyncClient(timeout=CH_TIMEOUT, auth=(CH_API_KEY, "")) as c:
        profile, officers = await asyncio.gather(
            _ch_get(c, f"/company/{n}"),
            _ch_get(c, f"/company/{n}/officers", {"items_per_page": 100}))
    if profile is None:
        raise HTTPException(404, f"No company {n} on the Companies House register.")

    today = date.today()
    status = profile.get("company_status", "")
    items = []
    if status != "active":
        items.append(_item("status", "Company status", "info",
                           f"Companies House lists this company as '{status}', so the "
                           f"usual deadlines may not apply."))
    else:
        items += [check_accounts(profile, today), check_confirmation(profile, today),
                  *check_corporation_tax(profile, today), check_directors(officers),
                  check_ico(profile)]
    order = {"overdue": 0, "due_soon": 1, "todo": 2, "unknown": 3, "info": 4, "ok": 5}
    items = sorted([i for i in items if i], key=lambda i: (order[i["status"]], i["due"] or "9"))

    office = profile.get("registered_office_address") or {}
    result = {
        "company": {
            "number": n,
            "name": profile.get("company_name"),
            "status": status,
            "type": profile.get("type"),
            "incorporated": profile.get("date_of_creation"),
            "registered_office": ", ".join(
                v for v in (office.get("address_line_1"), office.get("locality"),
                            office.get("postal_code")) if v),
        },
        "items": items,
        "checked": today.isoformat(),
        "disclaimer": DISCLAIMER,
    }
    if len(_cache) > 1000:
        _cache.clear()
    _cache[n] = (time.time() + 3600, result)
    return result


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000)
