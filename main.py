from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
from uuid import uuid4
from datetime import date
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from bigquery_repository import BigQueryRepository
from config import Settings, get_settings
from models import MediaPlanRequest, MediaPlanResponse
from planner import plan_media, suggest_slots
from refine import refine_plan_for_roas
from selection_v2 import plan_media_v2, to_editable_rows
from sponsorship import router as sponsorship_router


app = FastAPI(title="Noon Media Planner API")
app.include_router(sponsorship_router)
BRAND_CODES_PATH = Path(__file__).with_name("brand_codes.csv")
FALLBACK_FX_RATES = {"AED": 3.6725, "SAR": 3.75, "EGP": 50.0}
FX_CACHE: dict[str, object] = {"expires_at": 0.0, "rates": FALLBACK_FX_RATES.copy()}
logger = logging.getLogger("media_planner")

# Planning priorities: budget utilisation first, requested allocation splits
# second, and portfolio-size guidance last.
MIN_BUDGET_UTILIZATION_PCT = 95.0
MAX_SPLIT_DEVIATION_PCT = 10.0

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

def is_bigquery_error(exc: Exception) -> bool:
    exc_module = type(exc).__module__
    exc_text = str(exc) or type(exc).__name__
    return (
        exc_module.startswith(("google.api_core", "google.cloud.bigquery", "google.auth"))
        or "bigquery" in exc_module.lower()
        or "bigquery" in exc_text.lower()
        or "noonbiadmon." in exc_text.lower()
    )


def support_error_response(
    status_code: int,
    source: str,
    message: str,
    contact: str,
    reference: str,
    technical_detail: str = "",
    endpoint: str = "",
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": {
                "message": message,
                "source": source,
                "contact": contact,
                "reference": reference,
                "technical_detail": technical_detail[:2000],
                "endpoint": endpoint,
            }
        },
    )


@app.exception_handler(RequestValidationError)
def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    reference = uuid4().hex[:10].upper()
    logger.warning("Invalid media planner request [%s] path=%s errors=%s", reference, request.url.path, exc.errors())
    return support_error_response(
        422,
        "input",
        "Some campaign inputs are missing or invalid.",
        "Media Planning support POC",
        reference,
        "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', []))}: {error.get('msg', 'invalid value')}"
            for error in exc.errors()
        ),
        f"{request.method} {request.url.path}",
    )


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception):
    reference = uuid4().hex[:10].upper()
    logger.error(
        "Unhandled media planner error [%s] path=%s",
        reference,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    if is_bigquery_error(exc):
        return support_error_response(
            503,
            "bigquery",
            "BigQuery outage or no response from BigQuery. Please try again shortly.",
            "Data/BI POC",
            reference,
            f"{type(exc).__name__}: {str(exc) or 'No additional detail'}",
            f"{request.method} {request.url.path}",
        )
    return support_error_response(
        500,
        "application",
        "The Media Planner encountered an unexpected application error.",
        "Engineering POC",
        reference,
        f"{type(exc).__name__}: {str(exc) or 'No additional detail'}",
        f"{request.method} {request.url.path}",
    )


def get_repo(settings: Settings = Depends(get_settings)) -> BigQueryRepository:
    return BigQueryRepository(settings)


def gross_budget_from_net(net_amount: float, discount_pct: float) -> float:
    discount_factor = max(1 - (float(discount_pct or 0) / 100), 0.0001)
    return round(float(net_amount or 0) / discount_factor, 2)


def plan_failure_message(diagnostics: dict, fallback: str = "No plan rows generated.") -> str:
    omitted = diagnostics.get("omitted_selected_slots") or []
    if omitted:
        details = "; ".join(
            f"{item.get('slot_name') or item.get('slot_key')}: {item.get('reason') or 'could not be placed'}"
            for item in omitted
        )
        return f"No selected slot could be placed. {details}"
    return diagnostics.get("reason") or fallback


def budget_split_deviations(diagnostics: dict, reporting_threshold_pct: float = MAX_SPLIT_DEVIATION_PCT) -> list[str]:
    violations = []
    dimensions = (
        ("brand", diagnostics.get("brand_budget_split") or {}, diagnostics.get("actual_brand_budget_split") or {}),
        ("phase", diagnostics.get("phase_budget_split") or {}, diagnostics.get("actual_phase_budget_split") or {}),
        ("marketplace", diagnostics.get("marketplace_budget_split") or {}, diagnostics.get("actual_marketplace_budget_split") or {}),
        ("comcat", diagnostics.get("comcat_budget_split") or {}, diagnostics.get("actual_comcat_budget_split") or {}),
        ("objective", diagnostics.get("objective_budget_split") or {}, diagnostics.get("actual_objective_budget_split") or {}),
    )
    for dimension, requested, actual in dimensions:
        for name, target in requested.items():
            actual_value = float(actual.get(name, 0) or 0)
            target_value = float(target or 0)
            if abs(actual_value - target_value) > reporting_threshold_pct:
                violations.append(f"{dimension} '{name}' requested {target_value:.1f}% but received {actual_value:.1f}%")
    return violations


def split_deviation_notices(diagnostics: dict, reporting_threshold_pct: float = MAX_SPLIT_DEVIATION_PCT) -> list[dict]:
    notices = []
    dimensions = (
        ("brand", diagnostics.get("brand_budget_split") or {}, diagnostics.get("actual_brand_budget_split") or {}),
        ("phase", diagnostics.get("phase_budget_split") or {}, diagnostics.get("actual_phase_budget_split") or {}),
        ("marketplace", diagnostics.get("marketplace_budget_split") or {}, diagnostics.get("actual_marketplace_budget_split") or {}),
        ("comcat", diagnostics.get("comcat_budget_split") or {}, diagnostics.get("actual_comcat_budget_split") or {}),
        ("objective", diagnostics.get("objective_budget_split") or {}, diagnostics.get("actual_objective_budget_split") or {}),
    )
    reasons = diagnostics.get("split_constraint_reasons") or {}
    for dimension, requested, actual in dimensions:
        for name, target in requested.items():
            actual_value = float(actual.get(name, 0) or 0)
            target_value = float(target or 0)
            deviation = round(abs(actual_value - target_value), 2)
            if deviation > reporting_threshold_pct:
                notices.append({
                    "dimension": dimension,
                    "name": name,
                    "requested_pct": target_value,
                    "actual_pct": actual_value,
                    "deviation_pct": deviation,
                    "reason": reasons.get(f"{dimension}:{name}") or "Eligible inventory could not meet this split after applying date, rate-card, booking, minimum-buy, and per-slot budget constraints.",
                })
    return notices


def annotate_split_diagnostics(diagnostics: dict) -> None:
    diagnostics["budget_split_deviations"] = budget_split_deviations(diagnostics)
    diagnostics["split_deviation_notices"] = split_deviation_notices(diagnostics)
    diagnostics["budget_split_status"] = "closest_feasible" if diagnostics["budget_split_deviations"] else "matched"
    diagnostics["allocation_priority"] = [
        f"Reach at least {MIN_BUDGET_UTILIZATION_PCT:.0f}% budget utilisation",
        f"Keep requested budget splits within {MAX_SPLIT_DEVIATION_PCT:.0f} percentage points when feasible",
        "Use slot-count guidance only after utilisation and split targets",
    ]


def require_split_tolerance(diagnostics: dict) -> None:
    """Record split deviations without preventing the user from reviewing a plan.

    A plan with an infeasible requested split is still useful as an editable draft.
    The client presents any deviation greater than 10 percentage points with the
    specific feasibility reason before the user reviews the final plan.
    """
    annotate_split_diagnostics(diagnostics)


def validate_planning_request(req: MediaPlanRequest, *, allow_past_dates: bool = False) -> None:
    if req.end_date < req.start_date:
        raise HTTPException(status_code=400, detail="end_date must be on or after start_date")
    if not allow_past_dates and req.start_date < date.today():
        raise HTTPException(status_code=400, detail="start_date must be today or later")
    if req.budget <= 0:
        raise HTTPException(status_code=400, detail="on-deck budget must be positive")
    if not req.comcats:
        raise HTTPException(status_code=400, detail="select at least one comcat")
    if not req.countries:
        raise HTTPException(status_code=400, detail="select at least one country")
    if any(country.lower() not in {"ae", "sa", "eg"} for country in req.countries):
        raise HTTPException(status_code=400, detail="countries must be selected from ae, sa, eg")


def recommendation_starting_count(req: MediaPlanRequest) -> int:
    """Campaign-wide starting guidance; preview quality determines the final count."""
    return 6 if float(req.budget or 0) <= 10_000 else 10


@lru_cache(maxsize=1)
def load_static_brand_codes() -> tuple[str, ...]:
    if not BRAND_CODES_PATH.exists():
        return tuple()
    with BRAND_CODES_PATH.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        values = {
            str(row.get("brand_code") or "").strip()
            for row in reader
            if str(row.get("brand_code") or "").strip()
        }
    return tuple(sorted(values, key=str.lower))


def search_static_brand_codes(query: str, limit: int = 30) -> list[str]:
    q = str(query or "").strip().lower()
    if len(q) < 2:
        return []
    starts_with = []
    contains = []
    for code in load_static_brand_codes():
        lowered = code.lower()
        if lowered.startswith(q):
            starts_with.append(code)
        elif q in lowered:
            contains.append(code)
        if len(starts_with) >= limit:
            break
    remaining = max(limit - len(starts_with), 0)
    return starts_with + contains[:remaining]


def build_response(req: MediaPlanRequest, rows, diagnostics, repo, plan_id=None):
    allocated = round(sum(row.cost for row in rows), 2)
    offdeck_allocated = round(sum(row.cost for row in rows if str(row.buyType or "").upper() == "OFF-DECK"), 2)
    on_deck_allocated = round(allocated - offdeck_allocated, 2)
    net_budget = float((req.budget or 0) + (req.offdeck_budget or 0))
    gross_budget = float(req.total_budget or gross_budget_from_net(net_budget, req.discount_pct))
    on_deck_rows = [row for row in rows if str(row.buyType or "").upper() != "OFF-DECK"]
    views = sum(row.views or 0 for row in on_deck_rows)
    weighted_ctr_den = sum(max(row.views or 0, 0) for row in on_deck_rows)
    weighted_roas_den = sum(max(float(row.cost or row.net_amount or 0), 0.0) for row in on_deck_rows)
    expected_ctr = (
        sum((row.historical_ctr or 0.0) * max(row.views or 0, 0) for row in on_deck_rows) / weighted_ctr_den
        if weighted_ctr_den > 0 else 0.0
    )
    expected_roas = (
        sum((row.historical_roas or 0.0) * max(float(row.cost or row.net_amount or 0), 0.0) for row in on_deck_rows) / weighted_roas_den
        if weighted_roas_den > 0 else 0.0
    )
    confidence_values = [float(item.get("confidence_score") or 0.0) for item in diagnostics.get("suggested_slots", []) if isinstance(item, dict)]
    if not confidence_values:
        confidence_values = [min(max(float(getattr(row, "score", 0.0) or 0.0), 0.0), 1.0) for row in rows if getattr(row, "score", None) is not None]
    overall_confidence = round((sum(confidence_values) / len(confidence_values)) * 100, 1) if confidence_values else 0.0
    summary = {
        "brand": req.brand,
        "comcats": req.comcats,
        "countries": req.countries,
        "budget": req.budget,
        "total_budget": gross_budget,
        "net_budget": net_budget,
        "on_deck_budget": req.budget,
        "offdeck_budget": req.offdeck_budget,
        "discount_pct": req.discount_pct,
        "currency": req.currency,
        "allocated": allocated,
        "on_deck_allocated": on_deck_allocated,
        "offdeck_allocated": offdeck_allocated,
        "remaining": round(net_budget - allocated, 2),
        "estimated_views": views,
        "line_count": len(rows),
        "expected_ctr": round(expected_ctr, 4),
        "expected_roas": round(expected_roas, 4),
        "expected_reach": views,
        "overall_confidence": overall_confidence,
    }

    sheet_plan_code, sheet_plan_link = repo.save_plan(
        req,
        rows,
        summary,
        diagnostics,
        plan_code=plan_id,
    )
    summary["sheet_plan_code"] = sheet_plan_code
    summary["sheet_plan_link"] = sheet_plan_link
    summary["plan_id"] = sheet_plan_code
    return {"rows": rows, "summary": summary, "diagnostics": diagnostics}


def build_available_slots(req: MediaPlanRequest, inventory_rows, slot_meta, include_zero: bool = False):
    meta_by_normalized_key = {
        (country, str(slot_code or "").strip().lower()): meta
        for (country, slot_code), meta in slot_meta.items()
    }
    available_by_slot = {}
    for row in inventory_rows:
        available = max(int(row.get("available_views") or 0), 0)
        if available <= 0:
            continue
        country = row.get("country") or ""
        slot_code = row.get("slot_code") or ""
        meta = meta_by_normalized_key.get((country, str(slot_code).strip().lower()))
        if not country or not slot_code or not meta:
            continue
        key = (country, meta.get("slot_code") or slot_code)
        available_by_slot[key] = available_by_slot.get(key, 0) + available

    catalog_keys = set(available_by_slot)
    if include_zero:
        selected_countries = {str(country or "").lower() for country in req.countries}
        catalog_keys.update(
            (country, meta.get("slot_code") or slot_code)
            for (country, slot_code), meta in slot_meta.items()
            if not selected_countries or str(country or "").lower() in selected_countries
        )

    available_slots = []
    for key in catalog_keys:
        available = available_by_slot.get(key, 0)
        meta = meta_by_normalized_key.get((key[0], str(key[1]).strip().lower()), {})
        cpm_rate = float(meta.get("cpm_rate") or 0) or 0.0
        cpd_rate = float(meta.get("cpd_rate") or 0) or 0.0
        slot_name = str(meta.get("slot_name") or key[1]).strip()
        available_slots.append(
            {
                "country": key[0],
                "slot_code": key[1],
                "slot_name": slot_name,
                "page": str(meta.get("page") or meta.get("publisher") or "").strip(),
                "category": str(meta.get("category") or meta.get("page") or "").strip(),
                "zone": str(meta.get("zone") or "").strip(),
                "dimension": str(meta.get("dimension") or "").strip(),
                "publisher": str(meta.get("publisher") or "").strip(),
                "marketplace": str(meta.get("marketplace") or "").strip().lower(),
                "type": str(meta.get("type") or meta.get("pricing_model") or "CPM").strip(),
                "pricing_model": str(meta.get("pricing_model") or "CPM").strip(),
                "pricing_options": list(meta.get("pricing_options") or [str(meta.get("pricing_model") or "CPM").strip()]),
                "rate_available": meta.get("rate_available") is not False,
                "rate": float(meta.get("rate") or 0) or 0.0,
                "cpm_rate": cpm_rate,
                "cpd_rate": cpd_rate,
                "available_views": available,
            }
        )
    available_slots.sort(key=lambda slot: (slot["country"], -slot["available_views"], slot["slot_name"].lower()))
    return available_slots


def merge_manual_slot_inputs(req: MediaPlanRequest, repo: BigQueryRepository, inventory_rows, slot_meta):
    manual_keys = {str(value or "").strip().lower() for value in req.manual_slot_keys if str(value or "").strip()}
    if not manual_keys:
        return inventory_rows, slot_meta
    unrestricted_meta = repo.fetch_slot_meta(req, enforce_eligibility=False)
    unrestricted_inventory = repo.fetch_inventory(req, enforce_eligibility=False)
    merged_meta = dict(slot_meta)
    for (country, slot_code), meta in unrestricted_meta.items():
        if f"{country}|{slot_code}".lower() in manual_keys:
            merged_meta[(country, slot_code)] = meta
    existing_inventory_keys = {
        (row.get("dt"), str(row.get("country") or "").lower(), str(row.get("slot_code") or "").lower())
        for row in inventory_rows
    }
    merged_inventory = list(inventory_rows)
    for row in unrestricted_inventory:
        manual_key = f"{row.get('country') or ''}|{row.get('slot_code') or ''}".lower()
        inventory_key = (row.get("dt"), str(row.get("country") or "").lower(), str(row.get("slot_code") or "").lower())
        if manual_key in manual_keys and inventory_key not in existing_inventory_keys:
            merged_inventory.append(row)
            existing_inventory_keys.add(inventory_key)
    return merged_inventory, merged_meta


def refresh_regeneration_selection(req: MediaPlanRequest, suggestions: list[dict]) -> None:
    excluded = {str(key or "").strip() for key in req.excluded_slot_keys if str(key or "").strip()}
    retained = [key for key in req.selected_slot_keys if key and key not in excluded]
    retained_set = set(retained)
    req.manual_slot_keys = [key for key in req.manual_slot_keys if key in retained_set]
    req.foc_slot_keys = [key for key in req.foc_slot_keys if key in retained_set]
    req.selected_slot_pricing = {
        key: value
        for key, value in req.selected_slot_pricing.items()
        if key in retained_set
    }
    for slot in suggestions:
        key = str(slot.get("slot_key") or "").strip()
        if not key or key in excluded or key in retained_set:
            continue
        retained.append(key)
        retained_set.add(key)
        req.selected_slot_pricing[key] = str(slot.get("pricing_model") or "CPM")
    req.selected_slot_keys = retained


@app.get("/")
def index(request: Request, settings: Settings = Depends(get_settings)):
    # Saved BAU plan links are "<app>/?plan=<code>", so a plan link must still open the planner.
    plan = (request.query_params.get("plan") or "").strip()
    if plan.upper().startswith("SP-"):
        # A sponsorship plan code opened on the root address belongs to the sponsorship tool.
        return RedirectResponse(f"/sponsorship?plan={quote(plan)}")
    if plan:
        return FileResponse("noon_media_planner.html", headers={"Cache-Control": "no-store"})
    page = Path("landing.html").read_text(encoding="utf-8")
    if settings.sponsorship_sample_dir:
        # Local copy has no BigQuery, so its BAU card opens the hosted planner instead.
        page = page.replace('href="/planner"', f'href="{settings.public_app_url}"')
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/planner")
def bau_planner():
    return FileResponse("noon_media_planner.html", headers={"Cache-Control": "no-store"})


@app.get("/sponsorship")
def sponsorship_planner():
    return FileResponse("sponsorship.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/options")
def list_options(repo: BigQueryRepository = Depends(get_repo)):
    return {
        "countries": ["ae", "sa", "eg"],
        "comcats": repo.list_comcats(),
        "slots": repo.fetch_slot_catalog(),
    }


@app.get("/api/fx-rates")
def fx_rates():
    now = time.time()
    if float(FX_CACHE.get("expires_at") or 0) > now:
        return {"base": "USD", "rates": FX_CACHE["rates"], "source": "cache"}
    try:
        with urlopen("https://open.er-api.com/v6/latest/USD", timeout=4) as response:
            payload = json.loads(response.read().decode("utf-8"))
        source_rates = payload.get("rates") or {}
        rates = {
            currency: float(source_rates.get(currency) or FALLBACK_FX_RATES[currency])
            for currency in FALLBACK_FX_RATES
        }
        FX_CACHE.update({"expires_at": now + 3600, "rates": rates})
        return {"base": "USD", "rates": rates, "source": "open.er-api.com"}
    except Exception:
        FX_CACHE.update({"expires_at": now + 600, "rates": FALLBACK_FX_RATES.copy()})
        return {"base": "USD", "rates": FALLBACK_FX_RATES.copy(), "source": "fallback"}


@app.get("/api/brand-codes/search")
def search_brand_codes(q: str = "", limit: int = 30):
    return {
        "brand_codes": search_static_brand_codes(q, max(1, min(int(limit or 30), 50))),
    }


@app.post("/api/slot-preselection")
def slot_preselection(req: MediaPlanRequest, settings: Settings = Depends(get_settings), repo: BigQueryRepository = Depends(get_repo)):
    # Saved plans may be reopened to inspect their original preselection.
    # Creating a new plan still rejects a flight that starts in the past.
    validate_planning_request(req, allow_past_dates=True)
    req.brand_tag = req.brand_tag or repo.infer_brand_tag(req)
    historical_rows = repo.fetch_historical_performance(req)
    inventory_rows = repo.fetch_inventory(req)
    slot_meta = repo.fetch_slot_meta(req)
    suggestion_pool = suggest_slots(req, historical_rows, inventory_rows, slot_meta, settings, limit=None)
    available_slots = build_available_slots(req, inventory_rows, slot_meta)
    manual_inventory_rows = repo.fetch_inventory(req, enforce_eligibility=False)
    manual_slot_meta = repo.fetch_slot_meta(req, enforce_eligibility=False)
    manual_available_slots = [
        slot for slot in build_available_slots(req, manual_inventory_rows, manual_slot_meta, include_zero=True)
        if slot.get("rate_available") is not False
    ]
    offdeck_slots = repo.fetch_offdeck_slots(req, enforce_eligibility=False)
    preview_rows = []
    preview_diagnostics = {}
    starting_count = min(recommendation_starting_count(req), len(suggestion_pool))
    suggestions = suggestion_pool[:starting_count]
    next_suggestion_index = starting_count
    target_utilization_pct = MIN_BUDGET_UTILIZATION_PCT
    while suggestions:
        preview_req = req.model_copy(deep=True)
        preview_req.selected_slot_keys = [slot["slot_key"] for slot in suggestions]
        preview_req.manual_slot_keys = []
        preview_req.selected_slot_pricing = {
            slot["slot_key"]: slot.get("pricing_model") or "CPM"
            for slot in suggestions
        }
        # Preview is non-critical. A constrained/partial inventory must still
        # let an operator open preselection and manually choose a placement.
        try:
            preview_rows, preview_diagnostics = plan_media(preview_req, historical_rows, inventory_rows, slot_meta, settings)
        except Exception as exc:
            logger.warning("Slot preselection preview failed; returning recommendations: %s", exc)
            preview_diagnostics = {"preview_status": "unavailable"}
            break

        utilization = float(preview_diagnostics.get("budget_utilization_pct") or 0.0)
        # Remove a starting or added candidate when the optimizer cannot give
        # it a viable allocation.  The 6/10 starting point is therefore not a
        # minimum either: the final list contains only actionable placements.
        preview_spend_by_slot: dict[str, float] = {}
        for row in preview_rows:
            key = f"{row.country}|{row.slot_code}"
            preview_spend_by_slot[key] = preview_spend_by_slot.get(key, 0.0) + float(row.cost or 0)
        suggestions = [
            slot for slot in suggestions
            if preview_spend_by_slot.get(slot["slot_key"], 0.0) > 0
        ]

        # The 6/10 portfolio guidance is a starting point, not a utilisation
        # ceiling.  Add the next already-eligible recommendation when the
        # preview remains materially under the 95% target.  Per-slot caps,
        # rate validity, inventory and category/zone safeguards remain in the
        # planner; if the pool is exhausted, the returned diagnostics make the
        # genuine constraint visible instead of silently accepting a 35% plan.
        if utilization >= target_utilization_pct or next_suggestion_index >= len(suggestion_pool):
            break
        selected_keys = {str(slot.get("slot_key") or "") for slot in suggestions}
        next_slot = None
        while next_suggestion_index < len(suggestion_pool):
            candidate = suggestion_pool[next_suggestion_index]
            next_suggestion_index += 1
            if str(candidate.get("slot_key") or "") not in selected_keys:
                next_slot = candidate
                break
        if not next_slot:
            break
        suggestions.append(next_slot)
    preview_spend_by_slot: dict[str, float] = {}
    for row in preview_rows:
        key = f"{row.country}|{row.slot_code}"
        preview_spend_by_slot[key] = preview_spend_by_slot.get(key, 0.0) + float(row.cost or 0)
    for slot in suggestions:
        slot["preview_spend"] = round(preview_spend_by_slot.get(slot["slot_key"], 0.0), 2)
    return {
        "suggestions": suggestions,
        "available_slots": available_slots,
        "manual_available_slots": manual_available_slots,
        "offdeck_slots": offdeck_slots,
        "budget_preview": {
            "allocated": round(sum(float(row.cost or 0) for row in preview_rows), 2),
            "budget": req.budget,
            "utilization_pct": preview_diagnostics.get("budget_utilization_pct", 0.0),
        },
        "diagnostics": {
            "historical_rows": len(historical_rows),
            "inventory_rows": len(inventory_rows),
            "selected_countries": req.countries,
            "selected_comcats": req.comcats,
            "brand_tag": req.brand_tag,
            "recommended_slot_count": len(suggestions),
            "eligible_suggestion_pool_count": len(suggestion_pool),
            "recommendation_starting_count": starting_count,
            "preselection_utilization_target_pct": target_utilization_pct,
            "preselection_utilization_constrained": bool(
                float(preview_diagnostics.get("budget_utilization_pct") or 0.0) < target_utilization_pct
                and next_suggestion_index >= len(suggestion_pool)
            ),
            "preview_status": preview_diagnostics.get("preview_status", "available"),
        },
    }


@app.post("/api/media-plan", response_model=MediaPlanResponse)
def create_media_plan(req: MediaPlanRequest, engine: str = "v1", settings: Settings = Depends(get_settings), repo: BigQueryRepository = Depends(get_repo)):
    validate_planning_request(req)
    if str(engine).lower() == "v2":
        raise HTTPException(status_code=400, detail="engine v2 is disabled because it does not yet enforce the Media Planner split, rate-card, and budget rules")
    req.total_budget = gross_budget_from_net(req.budget + req.offdeck_budget, req.discount_pct)

    req.brand_tag = req.brand_tag or repo.infer_brand_tag(req)
    historical_rows = repo.fetch_historical_performance(req)
    inventory_rows = repo.fetch_inventory(req)
    slot_meta = repo.fetch_slot_meta(req)
    inventory_rows, slot_meta = merge_manual_slot_inputs(req, repo, inventory_rows, slot_meta)

    if str(engine).lower() == "v2":
        v2_rows, diagnostics = plan_media_v2(req, historical_rows, inventory_rows, slot_meta, settings)
        rows = to_editable_rows(v2_rows, req)
        diagnostics.update({"selected_comcats": req.comcats, "selected_countries": req.countries, "brand_tag": req.brand_tag, "engine": "v2"})
        if not rows:
            raise HTTPException(status_code=422, detail={"message": plan_failure_message(diagnostics, "No plan rows generated for the selected inputs."), "diagnostics": diagnostics})
        return build_response(req, rows, diagnostics, repo)

    rows, diagnostics = plan_media(req, historical_rows, inventory_rows, slot_meta, settings)
    diagnostics.update({"selected_comcats": req.comcats, "selected_countries": req.countries, "brand_tag": req.brand_tag, "engine": "v1"})
    if not rows:
        raise HTTPException(status_code=422, detail={"message": plan_failure_message(diagnostics), "diagnostics": diagnostics})
    require_split_tolerance(diagnostics)
    diagnostics["roas_refine"] = {
        "applied": False,
        "reason": "skipped to preserve the requested budget, phase, marketplace, comcat, and selected-slot allocation",
    }
    return build_response(req, rows, diagnostics, repo)


@app.post("/api/media-plan/{plan_id}/regenerate", response_model=MediaPlanResponse)
def regenerate_media_plan(plan_id: str, req: MediaPlanRequest, engine: str = "v1", settings: Settings = Depends(get_settings), repo: BigQueryRepository = Depends(get_repo)):
    validate_planning_request(req, allow_past_dates=True)
    if str(engine).lower() == "v2":
        raise HTTPException(status_code=400, detail="engine v2 is disabled because it does not yet enforce the Media Planner split, rate-card, and budget rules")
    req.total_budget = gross_budget_from_net(req.budget + req.offdeck_budget, req.discount_pct)
    req.brand_tag = req.brand_tag or repo.infer_brand_tag(req)
    historical_rows = repo.fetch_historical_performance(req)
    inventory_rows = repo.fetch_inventory(req)
    slot_meta = repo.fetch_slot_meta(req)
    replacement_req = req.model_copy(deep=True)
    replacement_req.selected_slot_keys = []
    replacement_req.manual_slot_keys = []
    replacement_req.selected_slot_pricing = {}
    replacement_req.foc_slot_keys = []
    replacement_suggestions = suggest_slots(
        replacement_req,
        historical_rows,
        inventory_rows,
        slot_meta,
        settings,
        limit=recommendation_starting_count(req),
    )
    refresh_regeneration_selection(req, replacement_suggestions)
    inventory_rows, slot_meta = merge_manual_slot_inputs(req, repo, inventory_rows, slot_meta)

    if str(engine).lower() == "v2":
        v2_rows, diagnostics = plan_media_v2(req, historical_rows, inventory_rows, slot_meta, settings)
        rows = to_editable_rows(v2_rows, req)
        diagnostics.update({"selected_comcats": req.comcats, "selected_countries": req.countries, "brand_tag": req.brand_tag, "engine": "v2", "regenerated": True, "regenerated_from": plan_id})
        if not rows:
            raise HTTPException(status_code=422, detail={"message": plan_failure_message(diagnostics, "No plan rows generated for the selected inputs."), "diagnostics": diagnostics})
        # Save regeneration as a new revision. Replacing a plan immediately after
        # streaming it can make BigQuery reject DELETE against its streaming buffer.
        return build_response(req, rows, diagnostics, repo)

    rows, diagnostics = plan_media(req, historical_rows, inventory_rows, slot_meta, settings)
    diagnostics.update({"selected_comcats": req.comcats, "selected_countries": req.countries, "brand_tag": req.brand_tag, "engine": "v1", "regenerated": True, "regenerated_from": plan_id})
    if not rows:
        raise HTTPException(status_code=422, detail={"message": plan_failure_message(diagnostics), "diagnostics": diagnostics})
    require_split_tolerance(diagnostics)
    return build_response(req, rows, diagnostics, repo)


@app.get("/api/media-plan/{plan_id}")
def get_media_plan(plan_id: str, repo: BigQueryRepository = Depends(get_repo)):
    plan = repo.get_saved_plan(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="plan not found")
    return plan


app.mount("/static", StaticFiles(directory="."), name="static")


# --- Excel export -----------------------------------------------------------
# The browser posts the structured plan built by planExportModel(); this turns
# it into a styled workbook. Cells arrive as raw numbers so real Excel number
# formats can be applied here rather than baking currency into strings.

_XLSX_HEAD_FILL = "FF1F2633"
_XLSX_BAND_FILL = "FFF4F6F9"
_XLSX_GRAND_FILL = "FFFFCF33"
_XLSX_PHASE_TINTS = ["FFEDF3FD", "FFFBEDF5", "FFEAF6F0", "FFFDF4E8", "FFF0EEFB", "FFF2F3F5"]
_XLSX_PHASE_ACCENTS = ["FF1A5FD4", "FFC43F8A", "FF1A8F5A", "FFC47A1A", "FF5B4BC4", "FF8A8F9C"]


def _xlsx_number_format(col_type: str, currency: str) -> str | None:
    if col_type == "usd":
        return '"$"#,##0'
    if col_type == "cur":
        return f'"{currency} "#,##0'
    if col_type == "rate":
        return '#,##0.00'
    if col_type == "int":
        return '#,##0'
    return None


@app.post("/api/export/xlsx")
def export_xlsx(model: dict):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:  # pragma: no cover - depends on deployment image
        raise HTTPException(status_code=500, detail=f"openpyxl is not installed: {exc}") from exc

    columns = model.get("columns") or []
    if not columns:
        raise HTTPException(status_code=400, detail="No columns supplied.")
    currency = str(model.get("currency") or "USD")
    ncol = len(columns)

    wb = Workbook()
    ws = wb.active
    ws.title = "Media plan"

    thin = Side(style="thin", color="FFE1E5EC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    row_at = 1

    def put(row, col, value, *, bold=False, size=10, colour="FF141821",
            fill=None, fmt=None, align=None, boxed=False):
        cell = ws.cell(row=row, column=col, value=value)
        cell.font = Font(name="Arial", size=size, bold=bold, color=colour)
        if fill:
            cell.fill = PatternFill("solid", fgColor=fill)
        if fmt:
            cell.number_format = fmt
        if align:
            cell.alignment = Alignment(horizontal=align, vertical="center")
        if boxed:
            cell.border = border
        return cell

    def merge(row, text, **kw):
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncol)
        put(row, 1, text, **kw)

    merge(row_at, model.get("title") or "Media plan", bold=True, size=16)
    ws.row_dimensions[row_at].height = 24
    row_at += 1
    if model.get("subtitle"):
        merge(row_at, model["subtitle"], size=9, colour="FF5B6472")
        row_at += 1
    row_at += 1

    for label, value in model.get("meta") or []:
        put(row_at, 1, label, bold=True, colour="FF5B6472", fill=_XLSX_BAND_FILL)
        put(row_at, 2, value)
        row_at += 1
    row_at += 1

    for header, span_from, span_to in (("Metric", 1, 3), ("Value", 4, 4), ("Note", 5, ncol)):
        ws.merge_cells(start_row=row_at, start_column=span_from, end_row=row_at, end_column=span_to)
        put(row_at, span_from, header, bold=True, colour="FFFFFFFF", fill=_XLSX_HEAD_FILL,
            align="right" if header == "Value" else "left")
    row_at += 1
    for label, value, mtype, note in model.get("metrics") or []:
        ws.merge_cells(start_row=row_at, start_column=1, end_row=row_at, end_column=3)
        put(row_at, 1, label, bold=True, fill=_XLSX_BAND_FILL)
        put(row_at, 4, value, fill=_XLSX_BAND_FILL, align="right",
            fmt=_xlsx_number_format(mtype, currency))
        ws.merge_cells(start_row=row_at, start_column=5, end_row=row_at, end_column=ncol)
        put(row_at, 5, note, colour="FF5B6472", fill=_XLSX_BAND_FILL)
        row_at += 1
    row_at += 1

    header_row = row_at
    for idx, col in enumerate(columns, start=1):
        numeric = col.get("type") in ("int", "usd", "cur", "rate")
        put(header_row, idx, col.get("label") or "", bold=True, size=9, colour="FFFFFFFF",
            fill=_XLSX_HEAD_FILL, align="right" if numeric else "left", boxed=True)
    ws.row_dimensions[header_row].height = 22
    row_at += 1

    def write_cells(values, *, fill=None, bold=False):
        for idx, raw in enumerate(values, start=1):
            col = columns[idx - 1]
            numeric = col.get("type") in ("int", "usd", "cur", "rate")
            put(row_at, idx, raw, bold=bold, size=9, fill=fill, boxed=True,
                align="right" if numeric else "left",
                fmt=_xlsx_number_format(col.get("type"), currency) if numeric else None)

    for gi, group in enumerate(model.get("groups") or []):
        tint = _XLSX_PHASE_TINTS[gi % len(_XLSX_PHASE_TINTS)]
        accent = _XLSX_PHASE_ACCENTS[gi % len(_XLSX_PHASE_ACCENTS)]
        label = (
            f"{group.get('name')}  —  {group.get('count')} "
            f"placement{'' if group.get('count') == 1 else 's'}  ·  {group.get('share')}% of plan"
        )
        merge(row_at, label, bold=True, colour=accent, fill=tint)
        row_at += 1
        for ri, row_values in enumerate(group.get("rows") or []):
            write_cells(row_values, fill="FFFAFBFC" if ri % 2 else "FFFFFFFF")
            row_at += 1
        write_cells(group.get("subtotal") or [], fill=_XLSX_BAND_FILL, bold=True)
        row_at += 1

    if model.get("grand"):
        write_cells(model["grand"], fill=_XLSX_GRAND_FILL, bold=True)
        row_at += 1

    # The same caveat the printed summary closes with, so a partner who is sent
    # the workbook instead of the PDF is told why the CPD rows have no views.
    if model.get("footnote"):
        row_at += 1
        ws.merge_cells(start_row=row_at, start_column=1, end_row=row_at, end_column=ncol)
        cell = put(row_at, 1, model["footnote"], size=9, colour="FF3A4252")
        cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        ws.row_dimensions[row_at].height = 28
        row_at += 1

    # No frozen panes: the sheet is a deliverable to read and reshare, not a
    # console to scroll, and a split pane gets in the way when it is pasted on
    # or re-exported. Size each column to its content instead.
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(ncol)}{header_row}"
    for idx, col in enumerate(columns, start=1):
        widest = len(str(col.get("label") or ""))
        for group in model.get("groups") or []:
            for row_values in group.get("rows") or []:
                if idx - 1 < len(row_values):
                    widest = max(widest, len(str(row_values[idx - 1] or "")))
        ws.column_dimensions[get_column_letter(idx)].width = min(max(widest + 2, 9), 42)

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    filename = re.sub(r"[^A-Za-z0-9_.-]", "_", str(model.get("filename") or "media_plan"))
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}.xlsx"'},
    )
