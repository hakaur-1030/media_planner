import unittest
from datetime import datetime

from bigquery_repository import LINE_HEADERS, LINE_SCHEMA, PLAN_TYPE_RUN_FIELDS, RUN_HEADERS, RUN_SCHEMA
from models import EditablePlanLine
from sponsorship import SponsorshipPlanRequest, build_plan_rows


def plan_request(**overrides):
    payload = {
        "sponsorship_type": "platform",
        "brands": ["samsung"],
        "country": "AE",
        "marketplace": "both",
        "comcats": ["mobiles"],
        "event": "Diwali 2026",
        "tier": "Tier 1",
        "start_date": "2026-12-01",
        "end_date": "2026-12-15",
        "discount_pct": 25,
        "currency": "AED",
        "lines": [
            {"from": "2026-12-01", "to": "2026-12-15", "page": "Event placements", "slot_name": "Logo integration",
             "buy_type": "CPM", "rate": 1, "impressions": 1_400_000, "note": "by hand"},
            {"from": "2026-12-04", "to": "2026-12-06", "page": "home_page", "category": "home_page", "zone": "2",
             "dimension": "App: 706x320 | Web: 1440x300", "marketplace": "core",
             "slot_code": "noon_ae_home_page_hp_hero_banner_2", "slot_name": "Hero Banner 2",
             "buy_type": "CPD", "rate": 10950, "impressions": 677_396, "available_views": 677_396},
        ],
    }
    payload.update(overrides)
    return SponsorshipPlanRequest.model_validate(payload)


class SponsorshipSaveTest(unittest.TestCase):
    def setUp(self):
        self.run_row, self.line_rows = build_plan_rows(plan_request(), "SP-TEST", datetime(2026, 12, 1, 9, 0, 0))

    def test_rows_fit_the_shared_plan_tables(self):
        self.assertEqual(RUN_HEADERS, [field.name for field in RUN_SCHEMA])
        self.assertEqual(LINE_HEADERS, [field.name for field in LINE_SCHEMA])
        self.assertEqual(set(self.run_row), set(RUN_HEADERS))
        for row in self.line_rows:
            self.assertEqual(set(row), set(LINE_HEADERS))

    def test_new_run_columns_are_nullable_additions_at_the_end(self):
        self.assertEqual(RUN_HEADERS[-len(PLAN_TYPE_RUN_FIELDS):], PLAN_TYPE_RUN_FIELDS)
        for field in RUN_SCHEMA[-len(PLAN_TYPE_RUN_FIELDS):]:
            self.assertEqual((field.field_type, field.mode), ("STRING", "NULLABLE"))

    def test_run_row_is_marked_as_sponsorship(self):
        self.assertEqual(self.run_row["plan_type"], "sponsorship")
        self.assertEqual(self.run_row["sponsorship_type"], "platform")
        self.assertEqual(self.run_row["event"], "Diwali 2026")
        self.assertEqual(self.run_row["tier"], "Tier 1")
        self.assertEqual(self.run_row["line_count"], 2)
        self.assertEqual(self.run_row["estimated_views"], 2_077_396)

    def test_money_follows_the_bau_line_convention(self):
        logo, hero = self.line_rows
        # CPM: impressions / 1000 x rate, then 25% off.
        self.assertEqual((logo["days"], logo["gross_amount"], logo["net_amount"]), (14, 1400.0, 1050.0))
        self.assertEqual((logo["gross_cpm"], logo["net_cpm"], logo["rate"]), (1.0, 0.75, 0.75))
        # CPD: day rate x days, whatever the impressions.
        self.assertEqual((hero["days"], hero["gross_amount"], hero["net_amount"]), (2, 21900.0, 16425.0))
        self.assertEqual((hero["gross_cpm"], hero["net_cpm"], hero["rate"]), (0.0, 0.0, 8212.5))
        self.assertEqual(self.run_row["budget_usd"], 23300.0)
        self.assertEqual(self.run_row["allocated_usd"], 17475.0)

    def test_lines_load_through_the_bau_line_model(self):
        # get_saved_plan maps stored lines into EditablePlanLine; a sponsorship line must fit it.
        for row in self.line_rows:
            EditablePlanLine.model_validate({**row, "id": row["line_id"], "buyType": row["buy_type"]})

    def test_bad_dates_are_rejected(self):
        with self.assertRaises(ValueError):
            build_plan_rows(plan_request(end_date="2026-12-01"), "SP-TEST", datetime(2026, 12, 1))
        outside = plan_request()
        outside.lines[1].to_date = outside.end_date.replace(day=20)
        with self.assertRaises(ValueError):
            build_plan_rows(outside, "SP-TEST", datetime(2026, 12, 1))


if __name__ == "__main__":
    unittest.main()
