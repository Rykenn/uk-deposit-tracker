"""FastAPI + HTMX application entrypoint for uk-deposit-tracker."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path

from fastapi import Cookie, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import services

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


def _gbp(value: float | int | None, decimals: int = 0) -> str:
    if value is None:
        return "—"
    v = float(value)
    sign = "-" if v < 0 else ""
    if decimals == 0:
        return f"{sign}£{abs(v):,.0f}"
    return f"{sign}£{abs(v):,.{decimals}f}"


templates.env.filters["gbp"] = _gbp

app = FastAPI(
    title="uk-deposit-tracker",
    description="Local-first UK Personal Finance Lakehouse Dashboard (PyHAT + DuckDB + dbt 2.0)",
    version="0.2.0",
)


def _resolve_mode(data_mode: str | None) -> str:
    if data_mode in ("demo", "private"):
        if data_mode == "private" and not services.has_private_data():
            return "demo"
        return data_mode
    return services.default_mode()


@app.get("/", response_class=HTMLResponse)
def dashboard_home(request: Request, data_mode: str | None = Cookie(default=None)):
    mode = _resolve_mode(data_mode)
    if not services.DUCKDB_PATH.exists():
        services.run_dbt_pipeline(mode=mode, run_tests=False)
    ctx = services.get_dashboard_data(mode)
    ctx["tx_ledger"] = services.query_transactions(mode, limit=50)
    ctx["request"] = request
    ctx["status"] = None
    return templates.TemplateResponse(request=request, name="index.html", context=ctx)


@app.post("/mode/{new_mode}")
def switch_mode(new_mode: str):
    target_mode = "private" if (new_mode == "private" and services.has_private_data()) else "demo"
    services.run_dbt_pipeline(mode=target_mode, run_tests=False)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie("data_mode", target_mode, httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------------------
# HTMX Partial Refresh & Forecast API
# ---------------------------------------------------------------------------


@app.get("/api/forecast", response_class=JSONResponse)
def api_forecast(
    starting_balance: float = 25000.0,
    monthly_contribution: float = 1000.0,
    horizon_months: int = 36,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    sim = services.simulate_savings_projection(
        starting_balance=starting_balance,
        monthly_contribution=monthly_contribution,
        horizon_months=horizon_months,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=include_lisa_bonus,
    )
    goals = services.evaluate_goals(
        goals=services.load_goals(mode),
        current_deposit_gbp=starting_balance,
        monthly_savings_rate=monthly_contribution,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=include_lisa_bonus,
    )
    milestones = []
    for g in goals:
        for t in g["tiers"]:
            milestones.append(
                {
                    "label": f"{g['label']} ({int(t['deposit_pct'])}%)",
                    "target_gbp": t["total_cash_needed_gbp"],
                    "months_needed": t["months_needed"],
                    "eta_label": t["eta_label"],
                    "is_reached": t["is_reached"],
                }
            )
    sim["milestones"] = milestones
    return JSONResponse(sim)


@app.get("/partials/kpis", response_class=HTMLResponse)
def partial_kpis(request: Request, data_mode: str | None = Cookie(default=None)):
    mode = _resolve_mode(data_mode)
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/kpi_cards.html", context=ctx)


@app.get("/partials/sync-badge", response_class=HTMLResponse)
def partial_sync_badge(request: Request, data_mode: str | None = Cookie(default=None)):
    mode = _resolve_mode(data_mode)
    return templates.TemplateResponse(
        request=request,
        name="partials/sync_badge.html",
        context={"request": request, "unsynced_changes": services.oltp.get_unsynced_change_count(mode)},
    )


@app.get("/partials/budget", response_class=HTMLResponse)
def partial_budget(
    request: Request,
    month: str | None = None,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    ctx = services.get_dashboard_data(mode, selected_month=month)
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)


def _sort_recurring_bills(bills: list[dict], sort_key: str, sort_dir: str) -> list[dict]:
    valid_keys = {
        "merchant_name": lambda r: str(r.get("merchant_name") or "").lower(),
        "cadence": lambda r: str(r.get("cadence") or "").lower(),
        "estimated_monthly_cost_gbp": lambda r: float(r.get("estimated_monthly_cost_gbp") or 0.0),
        "estimated_annual_cost_gbp": lambda r: float(r.get("estimated_annual_cost_gbp") or 0.0),
        "next_expected_date": lambda r: str(r.get("next_expected_date") or ""),
    }
    key_fn = valid_keys.get(sort_key, valid_keys["estimated_monthly_cost_gbp"])
    return sorted(bills, key=key_fn, reverse=(sort_dir != "asc"))


@app.get("/partials/recurring", response_class=HTMLResponse)
def partial_recurring(
    request: Request,
    sort: str = "estimated_monthly_cost_gbp",
    dir: str = "desc",
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    ctx = services.get_dashboard_data(mode)
    ctx["recurring_bills"] = _sort_recurring_bills(ctx["recurring_bills"], sort, dir)
    ctx["rec_sort"] = sort
    ctx["rec_dir"] = "asc" if dir == "asc" else "desc"
    ctx["recurring_notice"] = None
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/recurring_panel.html", context=ctx)


@app.post("/recurring/{bill_id}/dismiss", response_class=HTMLResponse)
def dismiss_recurring_route(
    request: Request,
    bill_id: str,
    sort: str = Form("estimated_monthly_cost_gbp"),
    dir: str = Form("desc"),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.dismiss_recurring_bill(mode, bill_id)
    ctx = services.get_dashboard_data(mode)
    ctx["recurring_bills"] = _sort_recurring_bills(ctx["recurring_bills"], sort, dir)
    ctx["rec_sort"] = sort
    ctx["rec_dir"] = "asc" if dir == "asc" else "desc"
    ctx["recurring_notice"] = res.title
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/recurring_panel.html", context=ctx)


@app.post("/recurring/{bill_id}/restore", response_class=HTMLResponse)
def restore_recurring_route(
    request: Request,
    bill_id: str,
    sort: str = Form("estimated_monthly_cost_gbp"),
    dir: str = Form("desc"),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.restore_recurring_bill(mode, bill_id)
    ctx = services.get_dashboard_data(mode)
    ctx["recurring_bills"] = _sort_recurring_bills(ctx["recurring_bills"], sort, dir)
    ctx["rec_sort"] = sort
    ctx["rec_dir"] = "asc" if dir == "asc" else "desc"
    ctx["recurring_notice"] = res.title
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/recurring_panel.html", context=ctx)


# ---------------------------------------------------------------------------
# Searchable Transactions Ledger & Per-Transaction Overrides (Spec 02)
# ---------------------------------------------------------------------------


@app.get("/partials/transactions", response_class=HTMLResponse)
def partial_transactions(
    request: Request,
    q: str = "",
    month: str = "",
    source: str = "",
    category: str = "",
    status: str = "",
    only_uncategorised: bool = False,
    page: int = 1,
    limit: int = 50,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    tx_ledger = services.query_transactions(
        mode=mode,
        q=q,
        month=month,
        source=source,
        category=category,
        status=status,
        only_uncategorised=only_uncategorised,
        page=page,
        limit=limit,
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/transactions_table.html",
        context={"request": request, "tx_ledger": tx_ledger},
    )


@app.get("/partials/transactions/{tx_id}", response_class=HTMLResponse)
def partial_transaction_detail(
    request: Request,
    tx_id: str,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    tx = services.get_transaction_detail(mode, tx_id)
    return templates.TemplateResponse(
        request=request,
        name="partials/transaction_drawer.html",
        context={
            "request": request,
            "tx": tx,
            "rule_categories": services.get_rule_categories(mode),
            "drawer_notice": None,
        },
        status_code=200 if tx else 404,
    )


@app.post("/transactions/{tx_id}/override", response_class=HTMLResponse)
def save_transaction_override_route(
    request: Request,
    tx_id: str,
    category_override: str = Form(""),
    note: str = Form(""),
    tags: str = Form(""),
    exclude_from_budget: str | None = Form(None),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.save_transaction_override(
        mode=mode,
        transaction_id=tx_id,
        category_override=category_override,
        note=note,
        tags=tags,
        exclude_from_budget=exclude_from_budget is not None,
    )
    tx = services.get_transaction_detail(mode, tx_id)
    resp = templates.TemplateResponse(
        request=request,
        name="partials/transaction_drawer.html",
        context={
            "request": request,
            "tx": tx,
            "rule_categories": services.get_rule_categories(mode),
            "drawer_notice": res.title if res.ok else f"Error: {res.detail}",
        },
    )
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshTransactions, refreshKpis, refreshBudget"
    return resp


@app.post("/transactions/{tx_id}/override/clear", response_class=HTMLResponse)
def clear_transaction_override_route(
    request: Request,
    tx_id: str,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.clear_transaction_override(mode=mode, transaction_id=tx_id)
    tx = services.get_transaction_detail(mode, tx_id)
    resp = templates.TemplateResponse(
        request=request,
        name="partials/transaction_drawer.html",
        context={
            "request": request,
            "tx": tx,
            "rule_categories": services.get_rule_categories(mode),
            "drawer_notice": res.title if res.ok else f"Error: {res.detail}",
        },
    )
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshTransactions, refreshKpis, refreshBudget"
    return resp


@app.get("/partials/goals", response_class=HTMLResponse)
def partial_goals(
    request: Request,
    starting_balance: float | None = None,
    monthly_contribution: float | None = None,
    horizon_months: int = 36,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    ctx = services.get_dashboard_data(mode)
    start_bal = float(starting_balance) if starting_balance is not None else ctx["current_deposit_gbp"]
    monthly_rate = float(monthly_contribution) if monthly_contribution is not None else ctx["default_monthly_savings"]

    ctx["goals"] = services.evaluate_goals(
        goals=services.load_goals(mode),
        current_deposit_gbp=start_bal,
        monthly_savings_rate=monthly_rate,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=include_lisa_bonus,
    )
    ctx["goal_assumptions"] = {
        "starting_balance": start_bal,
        "monthly_contribution": monthly_rate,
        "horizon_months": horizon_months,
        "annual_aer_pct": annual_aer_pct,
        "include_lisa_bonus": include_lisa_bonus,
    }
    ctx["request"] = request
    return templates.TemplateResponse(request=request, name="partials/goals_panel.html", context=ctx)


# ---------------------------------------------------------------------------
# Multi-Goal Planner CRUD (HTMX)
# ---------------------------------------------------------------------------


@app.post("/goals/add", response_class=HTMLResponse)
def add_goal(
    request: Request,
    label: str = Form(...),
    property_price_gbp: float = Form(...),
    deposit_tiers: str = Form("10, 15"),
    estimated_fees_gbp: float = Form(4000.0),
    post_exchange_buffer_gbp: float = Form(5000.0),
    include_uk_ftb_sdlt: str | None = Form(None),
    starting_balance: float | None = Form(None),
    monthly_contribution: float | None = Form(None),
    horizon_months: int = Form(36),
    annual_aer_pct: float = Form(4.5),
    include_lisa_bonus: str | None = Form("true"),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    parsed_tiers = []
    for part in deposit_tiers.split(","):
        try:
            val = float(part.strip().replace("%", ""))
            if 1.0 <= val <= 90.0:
                parsed_tiers.append(val)
        except ValueError:
            continue
    if not parsed_tiers:
        parsed_tiers = [10.0, 15.0]

    services.add_goal(
        mode,
        {
            "id": str(uuid.uuid4())[:8],
            "label": label.strip() or f"£{property_price_gbp:,.0f} Property",
            "property_price_gbp": float(property_price_gbp),
            "deposit_tiers_pct": sorted(set(parsed_tiers)),
            "estimated_fees_gbp": float(estimated_fees_gbp),
            "include_uk_ftb_sdlt": include_uk_ftb_sdlt is not None,
            "post_exchange_buffer_gbp": float(post_exchange_buffer_gbp),
        },
    )

    ctx = services.get_dashboard_data(mode)
    goals = services.load_goals(mode)
    start_bal = float(starting_balance) if starting_balance is not None else ctx["current_deposit_gbp"]
    monthly_rate = float(monthly_contribution) if monthly_contribution is not None else ctx["default_monthly_savings"]
    lisa_on = str(include_lisa_bonus).lower() in ("true", "1", "yes", "on")

    ctx["goals"] = services.evaluate_goals(
        goals=goals,
        current_deposit_gbp=start_bal,
        monthly_savings_rate=monthly_rate,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=lisa_on,
    )
    ctx["goal_assumptions"] = {
        "starting_balance": start_bal,
        "monthly_contribution": monthly_rate,
        "horizon_months": horizon_months,
        "annual_aer_pct": annual_aer_pct,
        "include_lisa_bonus": lisa_on,
    }
    ctx["request"] = request
    ctx["goal_notice"] = f"Added goal scenario '{label.strip()}'."
    resp = templates.TemplateResponse(request=request, name="partials/goals_panel.html", context=ctx)
    resp.headers["HX-Trigger"] = "refreshGoals"
    return resp


@app.post("/goals/delete/{goal_id}", response_class=HTMLResponse)
def delete_goal(
    request: Request,
    goal_id: str,
    starting_balance: float | None = Form(None),
    monthly_contribution: float | None = Form(None),
    horizon_months: int = Form(36),
    annual_aer_pct: float = Form(4.5),
    include_lisa_bonus: str | None = Form("true"),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    services.delete_goal(mode, goal_id)
    goals = services.load_goals(mode)

    ctx = services.get_dashboard_data(mode)
    start_bal = float(starting_balance) if starting_balance is not None else ctx["current_deposit_gbp"]
    monthly_rate = float(monthly_contribution) if monthly_contribution is not None else ctx["default_monthly_savings"]
    lisa_on = str(include_lisa_bonus).lower() in ("true", "1", "yes", "on")

    ctx["goals"] = services.evaluate_goals(
        goals=goals,
        current_deposit_gbp=start_bal,
        monthly_savings_rate=monthly_rate,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=lisa_on,
    )
    ctx["goal_assumptions"] = {
        "starting_balance": start_bal,
        "monthly_contribution": monthly_rate,
        "horizon_months": horizon_months,
        "annual_aer_pct": annual_aer_pct,
        "include_lisa_bonus": lisa_on,
    }
    ctx["request"] = request
    ctx["goal_notice"] = "Removed goal scenario."
    resp = templates.TemplateResponse(request=request, name="partials/goals_panel.html", context=ctx)
    resp.headers["HX-Trigger"] = "refreshGoals"
    return resp


# ---------------------------------------------------------------------------
# Budgeting & Uncategorised Rule Actions (HTMX)
# ---------------------------------------------------------------------------


@app.post("/budgets/save", response_class=HTMLResponse)
async def save_budgets_route(request: Request, data_mode: str | None = Cookie(default=None)):
    mode = _resolve_mode(data_mode)
    form = await request.form()
    selected_month = str(form.get("month") or "").strip() or None
    budgets = services.load_budgets(mode)
    rollover_flags: dict[str, bool] = {}
    for cat in services.load_categories(mode):
        cat_key = cat["key"]
        raw_val = form.get(f"budget_{cat_key}")
        if raw_val is not None:
            try:
                budgets[cat_key] = max(0.0, float(raw_val))
            except ValueError:
                pass
        rollover_flags[cat_key] = form.get(f"rollover_{cat_key}") is not None
    services.save_budgets(mode, budgets, rollover_flags=rollover_flags)

    ctx = services.get_dashboard_data(mode, selected_month=selected_month)
    ctx["request"] = request
    ctx["budget_notice"] = "Monthly budgets & rollover settings saved."
    return templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)


@app.post("/categories/add", response_class=HTMLResponse)
def add_category_route(
    request: Request,
    name: str = Form(...),
    monthly_budget: float = Form(0.0),
    month: str | None = Form(None),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.create_category(mode=mode, name=name, monthly_budget=monthly_budget)
    ctx = services.get_dashboard_data(mode, selected_month=month)
    ctx["request"] = request
    ctx["budget_notice"] = res.title if res.ok else f"{res.title}: {res.detail}"
    return templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)


@app.post("/categories/delete", response_class=HTMLResponse)
def delete_category_route(
    request: Request,
    key: str = Form(...),
    month: str | None = Form(None),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.delete_category(mode=mode, key=key)
    ctx = services.get_dashboard_data(mode, selected_month=month)
    ctx["request"] = request
    ctx["budget_notice"] = res.title if res.ok else f"{res.title}: {res.detail}"
    return templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)


@app.post("/rules/add", response_class=HTMLResponse)
def add_rule_route(
    request: Request,
    keyword: str = Form(...),
    category: str = Form(...),
    priority: int = Form(5),
    from_drawer: str | None = Form(None),
    tx_id: str | None = Form(None),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.add_category_rule(mode=mode, keyword=keyword, category=category, priority=priority)
    if from_drawer and tx_id:
        tx = services.get_transaction_detail(mode, tx_id)
        resp = templates.TemplateResponse(
            request=request,
            name="partials/transaction_drawer.html",
            context={
                "request": request,
                "tx": tx,
                "rule_categories": services.get_rule_categories(mode),
                "drawer_notice": res.title if res.ok else f"Error: {res.detail}",
            },
        )
        if res.ok:
            resp.headers["HX-Trigger"] = "refreshTransactions, refreshKpis, refreshBudget"
        return resp

    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["budget_notice"] = res.title if res.ok else f"Error: {res.detail}"
    resp = templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshKpis, refreshTransactions"
    return resp


@app.post("/rules/delete", response_class=HTMLResponse)
def delete_rule_route(
    request: Request,
    keyword: str = Form(...),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.delete_category_rule(mode=mode, keyword=keyword)
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["budget_notice"] = res.title if res.ok else f"Error: {res.detail}"
    resp = templates.TemplateResponse(request=request, name="partials/budget_panel.html", context=ctx)
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshKpis"
    return resp


# ---------------------------------------------------------------------------
# Data Controls: Live Balances, Amex Upload, Starling Sync & dbt Rebuild
# ---------------------------------------------------------------------------


@app.post("/accounts/add", response_class=HTMLResponse)
def add_account_route(
    request: Request,
    display_name: str = Form(...),
    account_type: str = Form("Savings"),
    asset_class: str = Form("asset"),
    is_house_deposit_eligible: str | None = Form(None),
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.add_account(
        mode=mode,
        display_name=display_name,
        account_type=account_type,
        asset_class=asset_class,
        is_house_deposit_eligible=is_house_deposit_eligible is not None,
    )
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["status"] = res
    return templates.TemplateResponse(request=request, name="partials/snapshots_table.html", context=ctx)


@app.post("/accounts/{account_name}/archive", response_class=HTMLResponse)
def archive_account_route(
    request: Request,
    account_name: str,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.set_account_active(mode=mode, account_name=account_name, is_active=False)
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["status"] = res
    return templates.TemplateResponse(request=request, name="partials/snapshots_table.html", context=ctx)


@app.post("/accounts/{account_name}/restore", response_class=HTMLResponse)
def restore_account_route(
    request: Request,
    account_name: str,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    res = services.set_account_active(mode=mode, account_name=account_name, is_active=True)
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["status"] = res
    return templates.TemplateResponse(request=request, name="partials/snapshots_table.html", context=ctx)


@app.post("/actions/snapshots", response_class=HTMLResponse)
async def log_snapshot_route(
    request: Request,
    data_mode: str | None = Cookie(default=None),
):
    mode = _resolve_mode(data_mode)
    form = await request.form()
    snapshot_date = str(form.get("snapshot_date") or date.today().isoformat()).strip()
    balances: dict[str, float] = {}
    for acct in services.list_accounts(mode, include_archived=False):
        slug = acct["account_name"]
        raw = form.get(f"balance_{slug}")
        if raw is None:
            raw = form.get(slug)
        if raw is not None and str(raw).strip() != "":
            try:
                balances[slug] = max(0.0, float(raw))
            except ValueError:
                pass
    res = services.upsert_dynamic_snapshots(
        mode=mode,
        snapshot_date=snapshot_date,
        balances_by_account=balances,
    )
    ctx = services.get_dashboard_data(mode)
    ctx["request"] = request
    ctx["status"] = res
    resp = templates.TemplateResponse(request=request, name="partials/snapshots_table.html", context=ctx)
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshKpis"
    return resp


@app.post("/actions/upload-amex", response_class=HTMLResponse)
async def upload_amex_route(
    request: Request,
    amex_file: UploadFile = File(...),
):
    content = await amex_file.read()
    res = services.save_uploaded_amex_csv(amex_file.filename or "amex_upload.csv", content)
    resp = templates.TemplateResponse(
        request=request,
        name="partials/sync_status.html",
        context={"request": request, "status": res},
    )
    if res.ok:
        resp.set_cookie("data_mode", "private", httponly=True, samesite="lax")
        resp.headers["HX-Trigger"] = "refreshKpis"
    return resp


@app.post("/actions/sync-starling", response_class=HTMLResponse)
def sync_starling_route(
    request: Request,
    from_date: str = Form("2026-01-01"),
    to_date: str = Form(default=date.today().isoformat()),
):
    res = services.sync_starling_and_rebuild(from_date=from_date, to_date=to_date)
    resp = templates.TemplateResponse(
        request=request,
        name="partials/sync_status.html",
        context={"request": request, "status": res},
    )
    if res.ok:
        resp.set_cookie("data_mode", "private", httponly=True, samesite="lax")
        resp.headers["HX-Trigger"] = "refreshKpis"
    return resp


@app.post("/actions/rebuild-dbt", response_class=HTMLResponse)
def rebuild_dbt_route(request: Request, data_mode: str | None = Cookie(default=None)):
    mode = _resolve_mode(data_mode)
    res = services.run_dbt_pipeline(mode=mode, run_tests=True)
    resp = templates.TemplateResponse(
        request=request,
        name="partials/sync_status.html",
        context={"request": request, "status": res},
    )
    if res.ok:
        resp.headers["HX-Trigger"] = "refreshKpis"
    return resp
