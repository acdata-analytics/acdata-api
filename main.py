"""
AC Data Analytics Ltd — UK Company Intelligence API
====================================================
A FastAPI service wrapping Companies House public data with enhanced search,
enrichment, and analytics. Ready to deploy to Render and list on RapidAPI.

Pricing tiers on RapidAPI:
- Basic (free): 100 requests/day
- Pro ($49/mo): 5,000 requests/day
- Ultra ($199/mo): 50,000 requests/day

Requires: fastapi, uvicorn, httpx, pydantic
"""

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx
import asyncio
import re
import os
from typing import Optional
from datetime import datetime

app = FastAPI(
    title="AC Data Analytics — UK Company Intelligence API",
    description="Enhanced search, analytics, and contact intelligence over UK Companies House data.",
    version="1.1.0",
    docs_url="/docs",
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

CH_BASE = "https://api.company-information.service.gov.uk"
CH_TIMEOUT = 15.0
CH_API_KEY = os.environ.get("CH_API_KEY", "")
if not CH_API_KEY:
    print("WARNING: CH_API_KEY not set — API calls will fail.")


# ── Models ──────────────────────────────────────────────────────────────────

class CompanySummary(BaseModel):
    company_number: str
    name: str
    status: str
    type: str
    incorporation_date: Optional[str] = None
    sic_codes: list[str] = []
    registered_office: dict = {}
    officers_count: Optional[int] = None

class CompanyDetail(CompanySummary):
    last_accounts_date: Optional[str] = None
    next_accounts_due: Optional[str] = None
    confirmation_statement_due: Optional[str] = None
    officers: list[dict] = []
    filing_history_summary: list[dict] = []

class SearchResults(BaseModel):
    query: str
    total_results: int
    items: list[CompanySummary]
    page: int
    items_per_page: int

class HealthResponse(BaseModel):
    status: str
    version: str
    timestamp: str


# ── Helpers ─────────────────────────────────────────────────────────────────

async def _ch_get(path: str, params: dict = None) -> dict:
    url = f"{CH_BASE}{path}"
    headers = {"Authorization": CH_API_KEY} if CH_API_KEY else {}
    async with httpx.AsyncClient(timeout=CH_TIMEOUT, headers=headers) as client:
        resp = await client.get(url, params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

def _summarise_company(raw: dict) -> CompanySummary:
    return CompanySummary(
        company_number=raw.get("company_number", ""),
        name=raw.get("company_name") or raw.get("title", ""),
        status=raw.get("company_status", ""),
        type=raw.get("company_type", ""),
        incorporation_date=raw.get("date_of_creation"),
        sic_codes=raw.get("sic_codes", []),
        registered_office=raw.get("registered_office_address", {}),
    )


# ── Contact Intelligence Helpers ────────────────────────────────────────────

COMMON_TLDS = [".co.uk", ".com", ".uk", ".io", ".tech", ".ai", ".ltd", ".org"]

def _clean_company_name(name: str) -> str:
    for suffix in ["LIMITED", "LTD", "LLP", "PLC", "INC", "GROUP", "SOLUTIONS",
                    "SERVICES", "TECHNOLOGIES", "TECHNOLOGY", "CONSULTING", "CONSULTANCY"]:
        name = re.sub(rf'\b{suffix}\b', '', name, flags=re.IGNORECASE)
    name = re.sub(r'[^a-zA-Z0-9\s]', '', name)
    return re.sub(r'\s+', '', name.strip().lower())

def _discover_domains(company_name: str) -> list[str]:
    base = _clean_company_name(company_name)
    if not base or len(base) < 3:
        return []
    return [f"{base}{tld}" for tld in COMMON_TLDS]

def _generate_candidate_emails(officers: list[dict], domains: list[str]) -> list[dict]:
    candidates = []
    for officer in officers:
        name = officer.get("name", "").lower().replace(",", "")
        parts = [p for p in name.split() if len(p) > 1]
        if len(parts) < 2:
            continue
        first, last = parts[0], parts[-1]
        for domain in domains[:2]:
            candidates.append({"email": f"{first}@{domain}", "confidence": "pattern"})
            candidates.append({"email": f"{first}.{last}@{domain}", "confidence": "pattern"})
            candidates.append({"email": f"{first[0]}.{last}@{domain}", "confidence": "pattern"})
    for domain in domains[:2]:
        for generic in [f"info@{domain}", f"hello@{domain}"]:
            if generic not in {c["email"] for c in candidates}:
                candidates.append({"email": generic, "confidence": "generic"})
    return candidates[:20]


# ── Routes ──────────────────────────────────────────────────────────────────

@app.get("/", response_model=HealthResponse)
async def root():
    return HealthResponse(status="ok", version="1.1.0", timestamp=datetime.utcnow().isoformat())

@app.get("/company/{company_number}", response_model=CompanyDetail)
async def get_company(company_number: str):
    profile = await _ch_get(f"/company/{company_number}")
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Company {company_number} not found")
    officers_raw = await _ch_get(f"/company/{company_number}/officers")
    officers = []
    if officers_raw:
        for o in officers_raw.get("items", [])[:10]:
            officers.append({
                "name": o.get("name"), "role": o.get("officer_role"),
                "appointed_on": o.get("appointed_on"),
                "nationality": o.get("nationality"),
                "country_of_residence": o.get("country_of_residence"),
            })
    filings_raw = await _ch_get(f"/company/{company_number}/filing-history", {"items_per_page": 5})
    filings = []
    if filings_raw:
        for f in filings_raw.get("items", []):
            filings.append({"date": f.get("date"), "type": f.get("type"), "description": f.get("description")})
    summary = _summarise_company(profile)
    summary.officers_count = officers_raw.get("total_results") if officers_raw else None
    return CompanyDetail(
        **summary.dict(),
        last_accounts_date=profile.get("last_full_members_list_date"),
        next_accounts_due=profile.get("accounts", {}).get("next_due"),
        confirmation_statement_due=profile.get("confirmation_statement", {}).get("next_due"),
        officers=officers, filing_history_summary=filings,
    )

@app.get("/search", response_model=SearchResults)
async def search_companies(
    q: str = Query(..., description="Company name search query", min_length=2),
    page: int = Query(1, ge=1),
    items_per_page: int = Query(10, ge=1, le=50),
):
    params = {"q": q, "start_index": (page - 1) * items_per_page, "items_per_page": items_per_page}
    raw = await _ch_get("/search/companies", params)
    if raw is None:
        raise HTTPException(status_code=502, detail="Companies House API unavailable")
    items = [_summarise_company(c) for c in raw.get("items", [])]
    return SearchResults(query=q, total_results=raw.get("total_results", 0), items=items, page=page, items_per_page=items_per_page)

@app.get("/officer/search")
async def search_officers(
    q: str = Query(..., description="Officer name search", min_length=2),
    items_per_page: int = Query(10, ge=1, le=50),
):
    raw = await _ch_get("/search/officers", {"q": q, "items_per_page": items_per_page})
    if raw is None:
        raise HTTPException(status_code=502, detail="Companies House API unavailable")
    results = []
    for item in raw.get("items", []):
        results.append({
            "name": item.get("title"), "officer_role": item.get("officer_role"),
            "company_name": item.get("company_name"), "company_number": item.get("company_number"),
            "appointed_on": item.get("appointed_on"),
        })
    return {"query": q, "total_results": raw.get("total_results", 0), "items": results}

@app.get("/contacts/{company_number}")
async def get_company_contacts(company_number: str):
    """
    **NEW** — Get contact intelligence for a UK company.
    Returns director names, discovered company domains, and candidate email addresses.
    Use this to find who to contact at a company.
    """
    profile = await _ch_get(f"/company/{company_number}")
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Company {company_number} not found")
    company_name = profile.get("company_name", "")
    officers_raw = await _ch_get(f"/company/{company_number}/officers")
    directors = []
    if officers_raw:
        for o in officers_raw.get("items", []):
            role = o.get("officer_role", "").lower()
            if any(r in role for r in ["director", "llp", "member"]):
                directors.append({"name": o.get("name"), "role": o.get("officer_role")})
    domains = _discover_domains(company_name)
    emails = _generate_candidate_emails(directors, domains) if directors else []
    return {
        "company_number": company_number,
        "company_name": company_name,
        "domains": domains[:5],
        "directors": directors[:5],
        "candidate_emails": emails,
    }


# ── Entry-point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
