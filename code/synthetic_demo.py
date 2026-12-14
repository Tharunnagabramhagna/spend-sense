"""Run a self-contained SpendSense demo on a wholly original synthetic dataset."""

from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from creative_approval import CreativeApprover
from evaluation.sample_audit import Evidence, audit_plan
from main import build_plan


SCHEMAS = {
    "case_scopes": """
        CREATE TABLE case_scopes (
            scope_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL,
            country TEXT,
            region TEXT,
            audience TEXT,
            age_band TEXT,
            platform TEXT,
            channel TEXT,
            eligible INTEGER NOT NULL,
            max_spend_usd REAL
        )
    """,
    "ads": """
        CREATE TABLE ads (
            ad_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            ad_source TEXT NOT NULL,
            brand TEXT,
            ad_copy TEXT,
            cta TEXT,
            media_path TEXT
        )
    """,
    "delivery_report": """
        CREATE TABLE delivery_report (
            delivery_id TEXT PRIMARY KEY,
            scope_id TEXT NOT NULL,
            delivery_date TEXT NOT NULL,
            impressions INTEGER,
            clicks INTEGER,
            spend_usd REAL NOT NULL,
            ad_id TEXT NOT NULL
        )
    """,
    "outcome_reports": """
        CREATE TABLE outcome_reports (
            report_id TEXT PRIMARY KEY,
            delivery_id TEXT NOT NULL,
            event TEXT NOT NULL,
            stage TEXT NOT NULL,
            count INTEGER,
            reported_on TEXT NOT NULL,
            settles_on TEXT
        )
    """,
    "secondary_reports": """
        CREATE TABLE secondary_reports (
            report_id TEXT PRIMARY KEY,
            delivery_id TEXT NOT NULL,
            metric TEXT NOT NULL,
            numerator INTEGER,
            denominator INTEGER,
            window_days INTEGER,
            reported_on TEXT NOT NULL,
            settles_on TEXT
        )
    """,
    "ad_limits": """
        CREATE TABLE ad_limits (
            limit_id TEXT PRIMARY KEY,
            scope_id TEXT NOT NULL,
            ad_id TEXT NOT NULL,
            max_spend_usd REAL,
            remaining_capacity INTEGER,
            effective_on TEXT NOT NULL,
            reported_on TEXT NOT NULL,
            reason TEXT NOT NULL
        )
    """,
    "ab_tests": """
        CREATE TABLE ab_tests (
            comparison_id TEXT NOT NULL,
            arm_id TEXT NOT NULL,
            delivery_id TEXT NOT NULL,
            changed_element TEXT NOT NULL,
            held_fixed TEXT NOT NULL,
            assignment_method TEXT,
            reported_on TEXT NOT NULL
        )
    """,
    "video_segment_metrics": """
        CREATE TABLE video_segment_metrics (
            segment_report_id TEXT PRIMARY KEY,
            delivery_id TEXT NOT NULL,
            segment_start_ms INTEGER NOT NULL,
            segment_end_ms INTEGER NOT NULL,
            playbacks_at_start INTEGER,
            cta_clicks INTEGER,
            reported_on TEXT NOT NULL
        )
    """,
}


def build_synthetic_dataset(data_dir):
    request = {
        "case_id": "case_demo_01",
        "campaign_id": "camp_demo_01",
        "question": "Allocate remaining budget to minimize cost per fulfilled order while keeping return rate <= 8%.",
        "as_of": "2026-03-10",
        "decision_deadline": "2026-03-12",
        "budget_usd": "150",
        "objective": "cost_per_outcome",
        "success_event": "fulfilled_order",
        "outcome_value_usd": "",
        "incentive_cost_usd": "",
        "secondary_metric": "return_rate",
        "secondary_operator": "<=",
        "secondary_limit_pct": "8",
    }
    with (data_dir / "sample_marketing_requests.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(request))
        writer.writeheader()
        writer.writerow(request)

    rows = {
        "case_scopes": (
            "INSERT INTO case_scopes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("scope_north_web", "case_demo_01", "US", "North", "Repeat shoppers", None, "Web", "feed", 1, 100.0),
                ("scope_south_web", "case_demo_01", "US", "South", "New shoppers", None, "Web", "feed", 1, 100.0),
            ],
        ),
        "ads": (
            "INSERT INTO ads VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("ad_alpha", "camp_demo_01", "campaign", "DemoGoods", "Same-day local dispatch on starter kits.", "Shop Now", None),
                ("ad_beta", "camp_demo_01", "campaign", "DemoGoods", "Free bundle upgrade on your first order.", "Order Today", None),
            ],
        ),
        "delivery_report": (
            "INSERT INTO delivery_report VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("deliv_demo_01", "scope_north_web", "2026-03-04", 2000, 120, 50.0, "ad_alpha"),
                ("deliv_demo_02", "scope_south_web", "2026-03-05", 1800, 110, 40.0, "ad_beta"),
            ],
        ),
        "outcome_reports": (
            "INSERT INTO outcome_reports VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("out_demo_01", "deliv_demo_01", "fulfilled_order", "outcome", 10, "2026-03-08", None),
                ("out_demo_02", "deliv_demo_02", "fulfilled_order", "outcome", 10, "2026-03-08", None),
            ],
        ),
        "secondary_reports": (
            "INSERT INTO secondary_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("sec_demo_01", "deliv_demo_01", "return_rate", 2, 50, 7, "2026-03-09", "2026-03-09"),
                ("sec_demo_02", "deliv_demo_02", "return_rate", None, 40, 7, "2026-03-09", "2026-03-14"),
            ],
        ),
    }

    for name, ddl in SCHEMAS.items():
        with closing(sqlite3.connect(data_dir / f"{name}.sqlite")) as db, db:
            db.execute(ddl)
            if name in rows:
                db.executemany(*rows[name])
    return request


def run_demo():
    with tempfile.TemporaryDirectory() as folder:
        data_dir = Path(folder)
        request = build_synthetic_dataset(data_dir)
        plan = build_plan(data_dir, request["case_id"], creative_approver=CreativeApprover())
        with Evidence(data_dir) as evidence:
            verdict = audit_plan(plan, request, evidence)
    return {"plan": plan, "audit": verdict}


if __name__ == "__main__":
    print(json.dumps(run_demo(), indent=2, ensure_ascii=False))
