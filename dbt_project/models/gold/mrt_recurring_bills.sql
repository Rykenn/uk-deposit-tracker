with expenses as (
    select
        transaction_id,
        trim(merchant_name) as merchant_name,
        source_system,
        category,
        transaction_date,
        month_start,
        cast(abs(amount_gbp) as decimal(12, 2)) as charge_gbp
    from {{ ref('int_unified_transactions') }}
    where amount_gbp < 0
      and trim(coalesce(merchant_name, '')) != ''
),

dataset_bounds as (
    select max(transaction_date) as latest_tx_date
    from expenses
),

ordered as (
    select
        *,
        lag(transaction_date) over (
            partition by merchant_name, source_system
            order by transaction_date asc, transaction_id asc
        ) as prev_date,
        row_number() over (
            partition by merchant_name, source_system
            order by transaction_date desc, transaction_id desc
        ) as recency_rank
    from expenses
),

gaps as (
    select
        *,
        case
            when prev_date is not null then datediff('day', prev_date, transaction_date)
            else null
        end as gap_days
    from ordered
),

grouped as (
    select
        merchant_name,
        source_system,
        arg_max(category, transaction_date) as category,
        count(*) as occurrence_count,
        count(distinct month_start) as distinct_months,
        min(transaction_date) as first_seen_date,
        max(transaction_date) as last_seen_date,
        median(gap_days) as median_gap_days,
        coalesce(stddev_pop(charge_gbp), 0.0) as amount_stddev_gbp,
        cast(round(avg(charge_gbp), 2) as decimal(12, 2)) as avg_amount_gbp,
        cast(round(min(charge_gbp), 2) as decimal(12, 2)) as min_amount_gbp,
        cast(round(max(charge_gbp), 2) as decimal(12, 2)) as max_amount_gbp,
        max(case when recency_rank = 1 then charge_gbp end) as latest_amount_gbp,
        max(case when recency_rank = 2 then charge_gbp end) as previous_amount_gbp
    from gaps
    group by merchant_name, source_system
),

classified as (
    select
        md5(lower(merchant_name) || '|' || source_system) as recurring_bill_id,
        merchant_name,
        source_system,
        category,
        case
            when distinct_months >= 3 and median_gap_days between 25 and 35 then 'monthly'
            when occurrence_count >= 4 and distinct_months >= 2 and median_gap_days between 6 and 8 then 'weekly'
            else null
        end as cadence,
        occurrence_count,
        first_seen_date,
        last_seen_date,
        latest_amount_gbp,
        previous_amount_gbp,
        avg_amount_gbp,
        min_amount_gbp,
        max_amount_gbp,
        amount_stddev_gbp
    from grouped
),

filtered as (
    select
        c.recurring_bill_id,
        c.merchant_name,
        c.source_system,
        c.category,
        c.cadence,
        c.occurrence_count,
        c.first_seen_date,
        c.last_seen_date,
        case
            when c.cadence = 'monthly' then cast(c.last_seen_date + interval 1 month as date)
            when c.cadence = 'weekly' then cast(c.last_seen_date + interval 7 day as date)
        end as next_expected_date,
        datediff('day', c.last_seen_date, b.latest_tx_date) as days_since_last_seen,
        case
            when c.cadence = 'monthly' then datediff('day', c.last_seen_date, b.latest_tx_date) <= 45
            when c.cadence = 'weekly' then datediff('day', c.last_seen_date, b.latest_tx_date) <= 21
            else false
        end as is_active,
        c.latest_amount_gbp,
        c.avg_amount_gbp,
        c.min_amount_gbp,
        c.max_amount_gbp,
        cast(
            round(
                case
                    when c.cadence = 'monthly' then c.latest_amount_gbp
                    when c.cadence = 'weekly' then c.latest_amount_gbp * 52.0 / 12.0
                end,
                2
            ) as decimal(12, 2)
        ) as estimated_monthly_cost_gbp,
        cast(
            round(
                case
                    when c.cadence = 'monthly' then c.latest_amount_gbp * 12.0
                    when c.cadence = 'weekly' then c.latest_amount_gbp * 52.0
                end,
                2
            ) as decimal(12, 2)
        ) as estimated_annual_cost_gbp,
        cast(
            round(coalesce(c.latest_amount_gbp - c.previous_amount_gbp, 0.0), 2)
            as decimal(12, 2)
        ) as price_change_gbp,
        (
            c.previous_amount_gbp is not null
            and (c.latest_amount_gbp - c.previous_amount_gbp) >= 0.50
            and (c.latest_amount_gbp - c.previous_amount_gbp) <= (c.previous_amount_gbp * 0.50)
        ) as has_price_increase
    from classified as c
    cross join dataset_bounds as b
    where c.cadence is not null
      and c.latest_amount_gbp > 0
      and (
          c.category in ('housing_bills', 'subscriptions', 'track/gym')
          or (c.amount_stddev_gbp / nullif(c.avg_amount_gbp, 0)) <= 0.25
      )
)

select *
from filtered
order by is_active desc, estimated_monthly_cost_gbp desc, merchant_name asc
