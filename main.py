"""
AC Data Analytics Ltd — UK Company Intelligence API
====================================================
A FastAPI service wrapping Companies House public data with enhanced search,
enrichment, and analytics. Ready to deploy to Render/Railway/Fly.io ($0 tier)
and list on RapidAPI marketplace.

Target pricing on RapidAPI:
- Free tier: 100 requests/month
- Basic: £9.99/month — 1,000 requests
- Pro: £29.99/month — 5,000 requests
- Enterprise: Custom

Requires: fastapi, uvicorn, httpx, pydantic
"""

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import httpx
import asyncio
from typing import Optional
from datetime import datetime

app = FastAPI(
    title="AC Data Analytics — UK Company Intelligence API",
    description="Enhanced search and analytics over UK Companies House data. "
                "Company lookup, officer search, filing history, and financial analysis.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# Companies House API base
import os
CH_BASE = "https://api.company-information.service.gov.uk"
CH_TIMEOUT = 15.0
CH_API_KEY = os.environ.get("CH_API_KEY", "")
if not CH_API_KEY:
    print("WARNING: CH_API_KEY not set — API calls will fail. Get one at https://developer.company-information.service.gov.uk/get-started")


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
    """Call Companies House public API."""
    url = f"{CH_BASE}{path}"
    headers = {"Authorization": CH_API_KEY} if CH_API_KEY else {}
    async with httpx.AsyncClient(timeout=CH_TIMEOUT, headers=headers) as client:
        resp = await client.get(url, params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()


def _summarise_company(raw: dict) -> CompanySummary:
    """Extract a CompanySummary from a raw CH response."""
    return CompanySummary(
        company_number=raw.get("company_number", ""),
        name=raw.get("company_name") or raw.get("title", ""),
        status=raw.get("company_status", ""),
        type=raw.get("company_type", ""),
        incorporation_date=raw.get("date_of_creation"),
        sic_codes=raw.get("sic_codes", []),
        registered_office=raw.get("registered_office_address", {}),
    )


# ── Routes ──────────────────────────────────────────────────────────────────

@app.get("/", response_model=HealthResponse)
async def root():
    """Health check and API metadata."""
    return HealthResponse(
        status="ok",
        version="1.0.0",
        timestamp=datetime.utcnow().isoformat(),
    )


@app.get("/company/{company_number}", response_model=CompanyDetail)
async def get_company(company_number: str):
    """
    Get full details for a UK company by its Companies House number.
    Includes officers (first 10) and recent filing history (last 5 items).
    """
    # Fetch company profile
    profile = await _ch_get(f"/company/{company_number}")
    if profile is None:
        raise HTTPException(status_code=404, detail=f"Company {company_number} not found")

    # Fetch officers in parallel
    officers_raw = await _ch_get(f"/company/{company_number}/officers")
    officers = []
    if officers_raw:
        for o in officers_raw.get("items", [])[:10]:
            officers.append({
                "name": o.get("name"),
                "role": o.get("officer_role"),
                "appointed_on": o.get("appointed_on"),
                "nationality": o.get("nationality"),
                "country_of_residence": o.get("country_of_residence"),
            })

    # Fetch filing history
    filings_raw = await _ch_get(f"/company/{company_number}/filing-history", {"items_per_page": 5})
    filings = []
    if filings_raw:
        for f in filings_raw.get("items", []):
            filings.append({
                "date": f.get("date"),
                "type": f.get("type"),
                "description": f.get("description"),
            })

    # Build response
    summary = _summarise_company(profile)
    summary.officers_count = officers_raw.get("total_results") if officers_raw else None
    return CompanyDetail(
        **summary.dict(),
        last_accounts_date=profile.get("last_full_members_list_date"),
        next_accounts_due=profile.get("accounts", {}).get("next_due"),
        confirmation_statement_due=profile.get("confirmation_statement", {}).get("next_due"),
        officers=officers,
        filing_history_summary=filings,
    )


@app.get("/search", response_model=SearchResults)
async def search_companies(
    q: str = Query(..., description="Company name search query", min_length=2),
    page: int = Query(1, ge=1),
    items_per_page: int = Query(10, ge=1, le=50),
):
    """
    Search UK companies by name. Returns paginated results with company summaries.
    """
    params = {"q": q, "start_index": (page - 1) * items_per_page, "items_per_page": items_per_page}
    raw = await _ch_get("/search/companies", params)
    if raw is None:
        raise HTTPException(status_code=502, detail="Companies House API unavailable")

    items = [_summarise_company(c) for c in raw.get("items", [])]
    total = raw.get("total_results", 0)

    return SearchResults(
        query=q,
        total_results=total,
        items=items,
        page=page,
        items_per_page=items_per_page,
    )


@app.get("/officer/search")
async def search_officers(
    q: str = Query(..., description="Officer name search", min_length=2),
    items_per_page: int = Query(10, ge=1, le=50),
):
    """Search for company officers by name across all UK companies."""
    raw = await _ch_get("/search/officers", {"q": q, "items_per_page": items_per_page})
    if raw is None:
        raise HTTPException(status_code=502, detail="Companies House API unavailable")

    results = []
    for item in raw.get("items", []):
        results.append({
            "name": item.get("title"),
            "officer_role": item.get("officer_role"),
            "date_of_birth_month": item.get("date_of_birth", {}).get("month"),
            "date_of_birth_year": item.get("date_of_birth", {}).get("year"),
            "company_name": item.get("company_name"),
            "company_number": item.get("company_number"),
            "appointed_on": item.get("appointed_on"),
        })

    return {"query": q, "total_results": raw.get("total_results", 0), "items": results}


# ── Entry-point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
