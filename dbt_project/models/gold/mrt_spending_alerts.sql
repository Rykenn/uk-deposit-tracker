with unified as (
    select
        transaction_id,
        source_system,
        transaction_date,
        month_start,
        trim(merchant_name) as merchant_name,
        category,
        amount_gbp
    from {{ ref('int_unified_transactions') }}
    where amount_gbp < 0
      and category != 'income'
),

dataset_bounds as (
    select
        max(month_start) as latest_month,
        max(transaction_date) as latest_tx_date
    from unified
),

-- 1. Category Spike: latest month spend exceeds prior 6-month average by >= 25% and >= £50
monthly_cat as (
    select
        month_start,
        category,
        cast(round(abs(sum(amount_gbp)), 2) as decimal(12, 2)) as spend_gbp
    from unified
    group by month_start, category
),

cat_baseline as (
    select
        m.category,
        b.latest_month,
        sum(case when m.month_start = b.latest_month then m.spend_gbp else 0.0 end) as latest_spend_gbp,
        avg(
            case
                when m.month_start < b.latest_month
                 and m.month_start >= cast(b.latest_month - interval 6 month as date)
                then m.spend_gbp
            end
        ) as prior_6m_avg_gbp,
        count(
            case
                when m.month_start < b.latest_month
                 and m.month_start >= cast(b.latest_month - interval 6 month as date)
                then 1
            end
        ) as prior_months_count
    from monthly_cat as m
    cross join dataset_bounds as b
    group by m.category, b.latest_month
),

category_spike_alerts as (
    select
        'spike_' || category || '_' || strftime(latest_month, '%Y%m') as alert_id,
        'category_spike' as alert_type,
        case
            when ((latest_spend_gbp - prior_6m_avg_gbp) / nullif(prior_6m_avg_gbp, 0)) >= 0.50 then 'high'
            else 'warning'
        end as severity,
        replace(category, '_', ' ') || ' spend up '
            || cast(round(100.0 * (latest_spend_gbp - prior_6m_avg_gbp) / nullif(prior_6m_avg_gbp, 0), 0) as integer)
            || '% in ' || strftime(latest_month, '%b %Y') as title,
        '£' || printf('%.0f', latest_spend_gbp)
            || ' vs £' || printf('%.0f', prior_6m_avg_gbp)
            || ' prior 6-month average (+£' || printf('%.0f', latest_spend_gbp - prior_6m_avg_gbp) || ')' as detail,
        cast(round(latest_spend_gbp - prior_6m_avg_gbp, 2) as decimal(12, 2)) as metric_value,
        latest_month as reference_date
    from cat_baseline
    where prior_months_count >= 2
      and prior_6m_avg_gbp > 0
      and latest_spend_gbp >= (prior_6m_avg_gbp * 1.25)
      and (latest_spend_gbp - prior_6m_avg_gbp) >= 50.00
),

-- 2. Possible Duplicate Charges: identical merchant, source, and amount within 2 days (excluding TfL)
dup_candidates as (
    select
        u.transaction_id,
        u.merchant_name,
        u.source_system,
        u.transaction_date,
        cast(abs(u.amount_gbp) as decimal(12, 2)) as charge_gbp,
        lag(u.transaction_date) over (
            partition by lower(u.merchant_name), u.source_system, u.amount_gbp
            order by u.transaction_date asc, u.transaction_id asc
        ) as prev_date,
        b.latest_tx_date
    from unified as u
    cross join dataset_bounds as b
    where lower(u.merchant_name) not like '%tfl%'
      and lower(u.merchant_name) not like '%transport for london%'
      and abs(u.amount_gbp) >= 2.00
),

possible_duplicate_alerts as (
    select
        'dup_' || md5(transaction_id) as alert_id,
        'possible_duplicate' as alert_type,
        'warning' as severity,
        'Possible duplicate: ' || merchant_name as title,
        'Two £' || printf('%.2f', charge_gbp)
            || ' charges on ' || source_system
            || ' within ' || cast(datediff('day', prev_date, transaction_date) as varchar) || ' day(s)' as detail,
        charge_gbp as metric_value,
        transaction_date as reference_date
    from dup_candidates
    where prev_date is not null
      and datediff('day', prev_date, transaction_date) between 0 and 2
      and transaction_date >= cast(latest_tx_date - interval 90 day as date)
    qualify row_number() over (
        partition by lower(merchant_name), source_system, charge_gbp, transaction_date
        order by transaction_id
    ) = 1
),

-- 3. Price Creep: recurring bills with a recent price increase
price_creep_alerts as (
    select
        'creep_' || recurring_bill_id as alert_id,
        'price_creep' as alert_type,
        'warning' as severity,
        merchant_name || ' rose by £' || printf('%.2f', price_change_gbp) as title,
        'Latest charge £' || printf('%.2f', latest_amount_gbp)
            || ' vs prior £' || printf('%.2f', latest_amount_gbp - price_change_gbp)
            || ' (' || cadence || ')' as detail,
        price_change_gbp as metric_value,
        last_seen_date as reference_date
    from {{ ref('mrt_recurring_bills') }}
    where has_price_increase = true
      and is_active = true
),

-- 4. UK Tax Year (5 April) ISA & LISA Allowance Countdown
latest_deposit as (
    select
        snapshot_date,
        uk_tax_year,
        lisa_allowance_remaining_gbp,
        total_isa_allowance_remaining_gbp,
        case
            when snapshot_date <= make_date(cast(extract(year from snapshot_date) as integer), 4, 5)
            then make_date(cast(extract(year from snapshot_date) as integer), 4, 5)
            else make_date(cast(extract(year from snapshot_date) as integer) + 1, 4, 5)
        end as tax_year_end_date
    from {{ ref('mrt_house_deposit_tracker') }}
    order by snapshot_date desc
    limit 1
),

isa_countdown_alerts as (
    select
        'isa_countdown_' || replace(uk_tax_year, '/', '_') as alert_id,
        'isa_tax_year_countdown' as alert_type,
        case
            when datediff('day', snapshot_date, tax_year_end_date) <= 30
                 and (lisa_allowance_remaining_gbp > 0 or total_isa_allowance_remaining_gbp > 0)
                then 'high'
            when datediff('day', snapshot_date, tax_year_end_date) <= 90
                 and lisa_allowance_remaining_gbp > 0
                then 'warning'
            else 'info'
        end as severity,
        cast(datediff('day', snapshot_date, tax_year_end_date) as varchar)
            || ' days until 5 April UK tax-year cutoff (' || uk_tax_year || ')' as title,
        '£' || printf('%.0f', lisa_allowance_remaining_gbp)
            || ' LISA and £' || printf('%.0f', total_isa_allowance_remaining_gbp)
            || ' total ISA allowance remaining' as detail,
        cast(datediff('day', snapshot_date, tax_year_end_date) as decimal(12, 2)) as metric_value,
        snapshot_date as reference_date
    from latest_deposit
),

unioned as (
    select * from category_spike_alerts
    union all
    select * from possible_duplicate_alerts
    union all
    select * from price_creep_alerts
    union all
    select * from isa_countdown_alerts
)

select *
from unioned
order by
    case severity when 'high' then 1 when 'warning' then 2 else 3 end asc,
    reference_date desc,
    alert_id asc
