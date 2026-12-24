"""End-to-end smoke tests for the OLAP + OLTP serving layer and PyHAT FastAPI endpoints.

Runs strictly against synthetic demo data (`data/demo/`) and cleans up any temporary
SQLite OLTP database created during the test run.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import oltp, services


def verify_domain_logic() -> None:
    # UK First-Time Buyer Stamp Duty (post-April 2025 rates)
    assert services.calculate_uk_ftb_sdlt(300_000) == 0.0
    assert services.calculate_uk_ftb_sdlt(350_000) == 2500.0
    assert services.calculate_uk_ftb_sdlt(425_000) == 6250.0
    assert services.calculate_uk_ftb_sdlt(450_000) == 7500.0

    # Time-horizon compounding simulator
    sim = services.simulate_savings_projection(
        starting_balance=25_000,
        monthly_contribution=1_000,
        horizon_months=24,
        annual_aer_pct=4.5,
        include_lisa_bonus=True,
    )
    assert len(sim["labels"]) == 25
    assert sim["ending_balance_gbp"] > 50_000
    print(f"[OK] Domain logic verified (24m projection: £{sim['ending_balance_gbp']:,.2f})")


def verify_oltp_and_hybrid_overlay() -> None:
    # Verify instant OLTP rule & custom category CRUD + live hybrid overlay on demo mode
    cat_res = services.create_category("demo", "CI Test Holidays", 150.0)
    assert cat_res.ok, cat_res
    rule_res = services.add_category_rule("demo", "ci_probe_merchant", "ci_test_holidays", 5)
    assert rule_res.ok, rule_res

    data = services.get_dashboard_data("demo")
    assert data["current_deposit_gbp"] > 0
    assert data["ytd"]["months"] == 12
    assert any(r["key"] == "ci_test_holidays" for r in data["budget_rows"])

    del_rule = services.delete_category_rule("demo", "ci_probe_merchant")
    assert del_rule.ok, del_rule
    del_cat = services.delete_category("demo", "ci_test_holidays")
    assert del_cat.ok, del_cat
    print(
        f"[OK] Hybrid OLAP+OLTP verified (demo deposit: £{data['current_deposit_gbp']:,.2f}, "
        f"net worth: £{data['current_net_worth_gbp']:,.2f})"
    )


def verify_http_endpoints(port: int = 8771) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/partials/sync-badge", timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.25)
        assert ready, "Uvicorn server did not become ready in time"

        for route in ("/", "/partials/kpis", "/partials/goals", "/partials/sync-badge"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{route}", headers={"Cookie": "data_mode=demo"})
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read().decode("utf-8")
                assert r.status == 200, f"{route} returned {r.status}"
                assert len(body) > 50, f"{route} returned unexpectedly empty body"
                if route == "/":
                    assert "<aside" in body
                    assert "mobileNavOpen" in body
                    for tab in ("overview", "transactions", "budgeting", "goals", "data"):
                        assert f"setTab('{tab}')" in body
                    assert body.count('id="oltp-sync-badge"') == 1
            print(f"[OK] GET {route} -> 200")

        req_fc = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/forecast?starting_balance=25000&monthly_contribution=1000&horizon_months=36&annual_aer_pct=4.5&include_lisa_bonus=true",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(req_fc, timeout=5) as r:
            payload = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert len(payload["balances"]) == 37
            assert len(payload["milestones"]) >= 1
        print(f"[OK] GET /api/forecast -> 200 (36m: £{payload['ending_balance_gbp']:,.2f})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def cleanup_demo_oltp() -> None:
    for p in oltp.DEMO_DATA_DIR.glob("app_oltp.db*"):
        p.unlink(missing_ok=True)


def main() -> None:
    try:
        verify_domain_logic()
        verify_oltp_and_hybrid_overlay()
        verify_http_endpoints()
    finally:
        cleanup_demo_oltp()


if __name__ == "__main__":
    main()
