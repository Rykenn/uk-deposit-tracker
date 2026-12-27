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
        recurring_bill_id,
        merchant_name,
        source_system,
        category,
        cadence,
        occurrence_count,
        first_seen_date,
        last_seen_date,
        case
            when cadence = 'monthly' then cast(last_seen_date + interval 1 month as date)
            when cadence = 'weekly' then cast(last_seen_date + interval 7 day as date)
        end as next_expected_date,
        latest_amount_gbp,
        avg_amount_gbp,
        min_amount_gbp,
        max_amount_gbp,
        cast(
            round(
                case
                    when cadence = 'monthly' then latest_amount_gbp
                    when cadence = 'weekly' then latest_amount_gbp * 52.0 / 12.0
                end,
                2
            ) as decimal(12, 2)
        ) as estimated_monthly_cost_gbp,
        cast(
            round(
                case
                    when cadence = 'monthly' then latest_amount_gbp * 12.0
                    when cadence = 'weekly' then latest_amount_gbp * 52.0
                end,
                2
            ) as decimal(12, 2)
        ) as estimated_annual_cost_gbp,
        cast(
            round(coalesce(latest_amount_gbp - previous_amount_gbp, 0.0), 2)
            as decimal(12, 2)
        ) as price_change_gbp,
        (
            previous_amount_gbp is not null
            and (latest_amount_gbp - previous_amount_gbp) >= 0.50
            and (latest_amount_gbp - previous_amount_gbp) <= (previous_amount_gbp * 0.50)
        ) as has_price_increase
    from classified
    where cadence is not null
      and latest_amount_gbp > 0
      and (
          category in ('housing_bills', 'subscriptions', 'track/gym')
          or (amount_stddev_gbp / nullif(avg_amount_gbp, 0)) <= 0.25
      )
)

select *
from filtered
order by estimated_monthly_cost_gbp desc, merchant_name asc
