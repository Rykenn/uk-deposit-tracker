"""End-to-end smoke tests for the OLAP + OLTP serving layer and PyHAT FastAPI endpoints.

Runs strictly against synthetic demo data (`data/demo/`) and cleans up any temporary
SQLite OLTP database created during the test run.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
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

    # Verify Spec 02: searchable ledger, single-tx override precedence, and budget exclusion math
    ledger = services.query_transactions("demo", limit=100)
    assert ledger["total_count"] > 50, "Expected >50 transactions in demo ledger"
    expenses = [tx for tx in ledger["items"] if tx["amount_gbp"] < 0 and tx["category"] != "shopping"]
    assert expenses, "Expected at least one non-shopping expense in demo ledger"
    target_tx = expenses[0]
    tx_id = target_tx["transaction_id"]
    orig_cat = target_tx["category"]
    tx_abs_amt = abs(float(target_tx["amount_gbp"]))

    before_dash = services.get_dashboard_data("demo")
    before_spend = float(before_dash["ytd"]["spending"])

    # Override ONLY this transaction's category and mark excluded from budget
    ov_res = services.save_transaction_override(
        mode="demo",
        transaction_id=tx_id,
        category_override="shopping",
        note="CI test reimbursed expense",
        tags="ci-test, reimbursable",
        exclude_from_budget=True,
    )
    assert ov_res.ok, ov_res

    detail = services.get_transaction_detail("demo", tx_id)
    assert detail is not None
    assert detail["category"] == "shopping"
    assert detail["rule_category"] == orig_cat
    assert detail["exclude_from_budget"] is True
    assert detail["note"] == "CI test reimbursed expense"
    assert detail["tags"] == "ci-test,reimbursable"

    # Excluded transaction remains visible in ledger with status=excluded, and drops from YTD active spend
    excl_ledger = services.query_transactions("demo", status="excluded")
    assert any(tx["transaction_id"] == tx_id for tx in excl_ledger["items"])
    after_dash = services.get_dashboard_data("demo")
    after_spend = float(after_dash["ytd"]["spending"])
    assert abs((before_spend - after_spend) - tx_abs_amt) < 0.02, (
        f"Expected spend to drop by £{tx_abs_amt:.2f}, got £{before_spend:.2f} -> £{after_spend:.2f}"
    )

    # Clear override and confirm restoration
    clr_res = services.clear_transaction_override("demo", tx_id)
    assert clr_res.ok, clr_res
    restored = services.get_transaction_detail("demo", tx_id)
    assert restored is not None and restored["category"] == orig_cat and restored["exclude_from_budget"] is False
    restored_dash = services.get_dashboard_data("demo")
    assert abs(float(restored_dash["ytd"]["spending"]) - before_spend) < 0.02

    print(
        f"[OK] Hybrid OLAP+OLTP & Spec 02 overrides verified (demo deposit: £{data['current_deposit_gbp']:,.2f}, "
        f"net worth: £{data['current_net_worth_gbp']:,.2f}, ledger: {ledger['total_count']} tx)"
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

        for route in ("/", "/partials/kpis", "/partials/goals", "/partials/sync-badge", "/partials/budget", "/partials/transactions"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{route}", headers={"Cookie": "data_mode=demo"})
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read().decode("utf-8")
                assert r.status == 200, f"{route} returned {r.status}"
                assert len(body) > 50, f"{route} returned unexpectedly empty body"
                if route == "/":
                    assert "<aside" in body
                    assert "mobileNavOpen" in body
                    assert "txDrawerOpen" in body
                    assert 'id="tx-filter-form"' in body
                    for tab in ("overview", "transactions", "budgeting", "goals", "data"):
                        assert f"setTab('{tab}')" in body
                    assert body.count('id="oltp-sync-badge"') == 1
                if route == "/partials/transactions":
                    assert 'id="transactions-table"' in body
            print(f"[OK] GET {route} -> 200")

        # Verify Spec 02 transaction drawer & override HTTP endpoints
        sample_tx = services.query_transactions("demo", limit=1)["items"][0]
        sample_id = sample_tx["transaction_id"]
        drawer_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/partials/transactions/{sample_id}",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(drawer_req, timeout=5) as r:
            drawer_body = r.read().decode("utf-8")
            assert r.status == 200
            assert sample_tx["merchant_name"] in drawer_body
        print(f"[OK] GET /partials/transactions/{sample_id} -> 200")

        ov_payload = urllib.parse.urlencode(
            {"category_override": "shopping", "note": "HTTP smoke", "tags": "smoke", "exclude_from_budget": "1"}
        ).encode("utf-8")
        ov_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/transactions/{sample_id}/override",
            data=ov_payload,
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(ov_req, timeout=5) as r:
            assert r.status == 200
            assert "refreshTransactions" in (r.headers.get("HX-Trigger") or "")
        print(f"[OK] POST /transactions/{sample_id}/override -> 200")

        clr_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/transactions/{sample_id}/override/clear",
            data=b"",
            headers={"Cookie": "data_mode=demo"},
            method="POST",
        )
        with urllib.request.urlopen(clr_req, timeout=5) as r:
            assert r.status == 200
            assert "refreshTransactions" in (r.headers.get("HX-Trigger") or "")
        print(f"[OK] POST /transactions/{sample_id}/override/clear -> 200")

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
