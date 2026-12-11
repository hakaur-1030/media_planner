"""Sponsorship plans: manual, slot-level data entry (no recommendations).

The only server-side job here is to tell the picker what can be booked: every
slot for the plan's country and dates, with its rate-card rate, forecast
capacity, and impressions still available after existing bookings.
"""
from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from bigquery_repository import normalize_pricing_model, slot_code_key
from config import Settings, get_settings
from models import Marketplace, MediaPlanRequest

router = APIRouter()


class SponsorshipInventoryRequest(BaseModel):
    country: str
    marketplace: Marketplace = "both"
    # Same window convention as BAU plans: 09:00 on start_date up to 08:59 on end_date.
    start_date: date
    end_date: date
    # Set when one slot is re-read for its own dates inside a plan.
    slot_code: str | None = None


def slot_marketplace(slot_code: str, slot_name: str, page: str) -> str:
    text = f"{slot_code} {slot_name} {page}".lower().replace("_", " ")
    return "supermall" if ("supermall" in text or "super mall" in text) else "core"


def slot_entry(*, country, slot_code, slot_name, page, pricing_model, cpm_rate, cpd_rate,
               forecast, booked, available, days, cpd_booked_dates=(), zone="", dimension="") -> dict:
    """One slot as the picker sees it.

    A CPD slot is bought by the day, not by the impression, so its availability is a
    yes or no per day: a day with any booking against it is taken, whatever the
    forecast says. `cpd_booked_dates` are the taken days inside the plan window.
    """
    # CPT and CPD are two names for the same per-day buy; everything downstream sees "CPD".
    pricing_model = normalize_pricing_model(pricing_model)
    cpd = pricing_model == "CPD"
    cpd_booked_dates = sorted(cpd_booked_dates) if cpd else []
    if forecast <= 0:
        status = "no_forecast"
    elif cpd:
        taken = len(cpd_booked_dates)
        status = "available" if not taken else "fully_booked" if taken >= days else "partly_booked"
        # The whole day's forecast comes with a free CPD slot; a taken one has nothing to offer.
        available = forecast if status == "available" else 0
    else:
        status = "fully_booked" if available <= 0 else "available"
    return {
        "slot_key": f"{country}|{slot_code}",
        "country": country,
        "slot_code": slot_code,
        "slot_name": slot_name or slot_code,
        "page": page or "Other",
        # Same slot_data fields the BAU plan lines carry.
        "category": page or "",
        "zone": zone,
        "dimension": dimension,
        "marketplace": slot_marketplace(slot_code, slot_name, page),
        "pricing_model": pricing_model,
        "cpm_rate": cpm_rate,
        "cpd_rate": cpd_rate,
        "forecast_views": forecast,
        "booked_views": booked,
        "available_views": available,
        "cpd_booked_days": len(cpd_booked_dates),
        "cpd_booked_dates": cpd_booked_dates,
        "status": status,
    }


def inventory_from_bigquery(req: SponsorshipInventoryRequest, settings: Settings) -> list[dict]:
    from bigquery_repository import BigQueryRepository

    repo = BigQueryRepository(settings)
    country = req.country.lower()
    days = (req.end_date - req.start_date).days
    plan_req = MediaPlanRequest(
        brand="sponsorship",
        countries=[country],
        marketplace=req.marketplace,
        start_date=req.start_date,
        end_date=req.end_date,
        budget=0,
        currency="USD",
        objective="visibility",
    )
    # Sponsorship is a manual pick, so the BAU ranking/eligibility gates do not apply.
    catalog = repo.fetch_slot_catalog(plan_req, enforce_eligibility=False)
    totals: dict[str, dict[str, int]] = defaultdict(lambda: {"forecast": 0, "booked": 0, "available": 0})
    # Days inside the flight (09:00 on the start date up to 08:59 on the end date) with
    # any booked views at all. For a CPD slot each of these days is taken.
    booked_dates: dict[str, set[str]] = defaultdict(set)
    for row in repo.fetch_inventory(plan_req, enforce_eligibility=False):
        if row["country"] != country:
            continue
        key = slot_code_key(row["slot_code"])
        bucket = totals[key]
        bucket["forecast"] += row["forecast_views"]
        bucket["booked"] += row["booked_views"]
        bucket["available"] += row["available_views"]
        if row["booked_views"] > 0 and req.start_date <= row["dt"] < req.end_date:
            booked_dates[key].add(row["dt"].isoformat())
    slots = []
    for item in catalog:
        if item["country"] != country:
            continue
        key = slot_code_key(item["slot_code"])
        bucket = totals[key]
        slots.append(slot_entry(
            country=country,
            slot_code=item["slot_code"],
            slot_name=item["slot_name"],
            page=item["page"],
            pricing_model=item["pricing_model"],
            cpm_rate=item["cpm_rate"],
            cpd_rate=item["cpd_rate"],
            forecast=bucket["forecast"],
            booked=bucket["booked"],
            available=bucket["available"],
            days=days,
            cpd_booked_dates=booked_dates[key] | set(item.get("cpd_booked_service_dates") or []),
            zone=item.get("zone") or "",
            dimension=item.get("dimension") or "",
        ))
    return slots


def inventory_from_sample(req: SponsorshipInventoryRequest, sample_dir: Path) -> list[dict]:
    """Local-only stand-in for BigQuery: a per-slot daily average, scaled to the plan's days."""
    country = req.country.lower()
    path = sample_dir / f"sponsorship_inventory_{country}.psv"
    if not path.exists():
        return []
    days = (req.end_date - req.start_date).days
    flight_dates = [(req.start_date + timedelta(days=offset)).isoformat() for offset in range(days)]
    slots = []
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            forecast = int(row["daily_forecast"] or 0) * days
            booked = int(row["daily_booked"] or 0) * days
            slots.append(slot_entry(
                country=country,
                slot_code=row["slot_code"],
                slot_name=row["slot_name"],
                page=row["page"],
                pricing_model=row["type"],
                cpm_rate=float(row["cpm_rate"] or 0),
                cpd_rate=float(row["cpd_rate"] or 0),
                forecast=forecast,
                booked=booked,
                available=max(forecast - booked, 0),
                days=days,
                # The sample only holds a daily average, so a booked slot counts as booked every day.
                cpd_booked_dates=flight_dates if booked > 0 else (),
                zone=row.get("zone") or "",
                dimension=" | ".join(
                    f"{label}: {row[key]}" for label, key in (("App", "app_dimension"), ("Web", "web_dimension"))
                    if row.get(key)
                ),
            ))
    return slots


@router.post("/api/sponsorship/inventory")
def sponsorship_inventory(req: SponsorshipInventoryRequest, settings: Settings = Depends(get_settings)):
    if req.end_date <= req.start_date:
        raise HTTPException(400, "The end date must be after the start date.")
    sample_dir = settings.sponsorship_sample_dir
    if sample_dir:
        slots, source = inventory_from_sample(req, Path(sample_dir)), "sample"
    else:
        slots, source = inventory_from_bigquery(req, settings), "bigquery"
    # Same rule as the BAU planner: a slot with no rate card price cannot be planned.
    slots = [slot for slot in slots if slot["cpm_rate"] or slot["cpd_rate"]]
    if req.marketplace != "both":
        slots = [slot for slot in slots if slot["marketplace"] == req.marketplace]
    if req.slot_code:
        wanted = slot_code_key(req.slot_code)
        slots = [slot for slot in slots if slot_code_key(slot["slot_code"]) == wanted]
    return {"source": source, "days": (req.end_date - req.start_date).days, "slots": slots}


# ---------------------------------------------------------------------------
# Saving. A sponsorship plan goes into the same two tables as a BAU plan, with
# plan_type = "sponsorship" on the run row and one line row per placement.
# ---------------------------------------------------------------------------

class SponsorshipLine(BaseModel):
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    page: str
    category: str = ""
    zone: str = ""
    dimension: str = ""
    marketplace: str = ""
    slot_code: str = ""
    slot_name: str
    buy_type: Literal["CPM", "CPD"]
    rate: float = Field(ge=0)          # rate card: CPM, or the day rate on a CPD line
    impressions: int = Field(gt=0)
    available_views: int = Field(0, ge=0)
    note: str = ""

    @field_validator("buy_type", mode="before")
    @classmethod
    def read_cpt_as_cpd(cls, value):
        return normalize_pricing_model(value)


class SponsorshipPlanRequest(BaseModel):
    sponsorship_type: Literal["platform", "category"]
    # Optional: a plan can be drawn up before the sponsor is known.
    brands: list[str] = Field(default_factory=list)
    country: str
    marketplace: Marketplace = "both"
    comcats: list[str] = Field(default_factory=list)
    event: str = Field(min_length=1)
    tier: str = Field(min_length=1)
    start_date: date
    end_date: date
    discount_pct: float = Field(0, ge=0, le=100)
    currency: str = "USD"
    lines: list[SponsorshipLine] = Field(min_length=1)


PHASE = "Full flight"  # what the BAU planner calls a plan with no phases


def build_plan_rows(req: SponsorshipPlanRequest, plan_code: str, created_at: datetime,
                    plan_link: str = "") -> tuple[dict, list[dict]]:
    """The media_plan_runs row and media_plan_lines rows for a sponsorship plan.

    Money follows the BAU line convention: `rate`, `net_cpm`, `cost` and `net_amount`
    are after discount; `gross_cpm` and `gross_amount` are rate card.
    """
    if req.end_date <= req.start_date:
        raise ValueError("The end date must be after the start date.")
    net_factor = 1 - req.discount_pct / 100
    brand = ", ".join(req.brands)
    line_rows = []
    for index, line in enumerate(req.lines, start=1):
        if line.to_date <= line.from_date:
            raise ValueError(f"{line.slot_name}: the end date must be after the start date.")
        if line.from_date < req.start_date or line.to_date > req.end_date:
            raise ValueError(f"{line.slot_name}: dates must fall within the plan dates.")
        days = (line.to_date - line.from_date).days
        cpd = line.buy_type == "CPD"
        gross = line.rate * days if cpd else line.impressions / 1000 * line.rate
        net = gross * net_factor
        line_rows.append({
            "plan_code": plan_code,
            "line_id": index,
            "from": line.from_date.isoformat(),
            "to": line.to_date.isoformat(),
            "country": req.country.lower(),
            "page": line.page,
            "asset": line.slot_name,
            "slot_name": line.slot_name,
            "days": days,
            "buy_type": line.buy_type,
            "rate": round(line.rate * net_factor, 4),
            "gross_cpm": 0.0 if cpd else float(line.rate),
            "net_cpm": 0.0 if cpd else round(line.rate * net_factor, 4),
            "views": line.impressions,
            "cost": round(net, 2),
            "gross_amount": round(gross, 2),
            "net_amount": round(net, 2),
            "discount_pct": float(req.discount_pct),
            "phase": PHASE,
            "brand": brand,
            "marketplace": line.marketplace,
            "category": line.category,
            "zone": line.zone,
            "dimension": line.dimension,
            "stype": "reach",
            "slot_code": line.slot_code,
            "score": 0.0,
            "available_views": line.available_views,
            "historical_ctr": None,
            "historical_roas": None,
            "historical_cpm": None,
            "note": line.note,
            "manual": True,
            "locked": False,
        })
    gross_total = sum(row["gross_amount"] for row in line_rows)
    net_total = sum(row["net_amount"] for row in line_rows)
    run_row = {
        "plan_code": plan_code,
        "created_at": created_at.isoformat(timespec="seconds") + "Z",
        "brand": req.brands[0] if req.brands else "",
        "brand_tag": "",
        "sub_brands": ", ".join(req.brands[1:]),
        "comcats": ", ".join(req.comcats),
        "countries": req.country.lower(),
        "marketplace": req.marketplace,
        "start_date": req.start_date.isoformat(),
        "end_date": req.end_date.isoformat(),
        "budget_usd": round(gross_total, 2),
        "discount_pct": float(req.discount_pct),
        "currency": req.currency,
        "budget_locked": False,
        "le_code": "",
        "notes": "",
        "objective": "sponsorship",
        "allocated_usd": round(net_total, 2),
        "remaining_usd": 0.0,
        "estimated_views": sum(row["views"] for row in line_rows),
        "line_count": len(line_rows),
        "plan_link": plan_link,
        "request_json": req.model_dump_json(by_alias=True),
        "diagnostics_json": "{}",
        "plan_type": "sponsorship",
        "sponsorship_type": req.sponsorship_type,
        "event": req.event.strip(),
        "tier": req.tier.strip(),
    }
    return run_row, line_rows


def plan_link_for(settings: Settings, plan_code: str) -> str:
    base = settings.public_app_url.strip().rstrip("/")
    return f"{base}/sponsorship?plan={plan_code}" if base else ""


def local_plan_path(sample_dir: str, plan_code: str) -> Path:
    # Local copy only: saved plans are kept as files so save and reopen can be tried without BigQuery.
    return Path(sample_dir) / "saved_plans" / f"{plan_code}.json"


@router.post("/api/sponsorship/plan")
def save_sponsorship_plan(req: SponsorshipPlanRequest, settings: Settings = Depends(get_settings)):
    now = datetime.utcnow()
    plan_code = f"SP-{now.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6].upper()}"
    try:
        run_row, line_rows = build_plan_rows(req, plan_code, now, plan_link_for(settings, plan_code))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    summary = {
        "plan_code": plan_code,
        "line_count": len(line_rows),
        "gross_usd": run_row["budget_usd"],
        "net_usd": run_row["allocated_usd"],
    }
    if settings.sponsorship_sample_dir:
        path = local_plan_path(settings.sponsorship_sample_dir, plan_code)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(run_row["request_json"], encoding="utf-8")
        return {"saved": True, "local": True, **summary}
    from bigquery_repository import BigQueryRepository

    BigQueryRepository(settings).save_sponsorship_plan(run_row, line_rows)
    return {"saved": True, "local": False, **summary}


@router.get("/api/sponsorship/plan/{plan_code}")
def get_sponsorship_plan(plan_code: str, settings: Settings = Depends(get_settings)):
    """The saved inputs of a sponsorship plan, so the tool can reopen it from its link."""
    code = plan_code.strip().upper()
    if not re.fullmatch(r"SP-[A-Z0-9-]{1,40}", code):
        raise HTTPException(404, "That is not a sponsorship plan code.")
    if settings.sponsorship_sample_dir:
        path = local_plan_path(settings.sponsorship_sample_dir, code)
        request_json = path.read_text(encoding="utf-8") if path.exists() else None
    else:
        from bigquery_repository import BigQueryRepository

        request_json = BigQueryRepository(settings).get_sponsorship_plan_request(code)
    if not request_json:
        raise HTTPException(404, f"No sponsorship plan found for {code}.")
    return {"plan_code": code, "request": json.loads(request_json)}
