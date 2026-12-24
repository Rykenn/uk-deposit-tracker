with deposit_progress as (
    select
        snapshot_date,
        month_start,
        uk_tax_year,
        house_deposit_balance_gbp as cumulative_deposit_savings_gbp,
        target_35k_gbp,
        remaining_to_35k_gbp,
        pct_to_35k,
        target_63750_gbp,
        remaining_to_63750_gbp,
        pct_to_63750,
        cast(
            house_deposit_balance_gbp
            - lag(house_deposit_balance_gbp) over (order by snapshot_date)
            as decimal(12, 2)
        ) as monthly_deposit_growth_gbp
    from {{ ref('mrt_house_deposit_tracker') }}
),

velocity as (
    select
        *,
        cast(
            round(
                avg(monthly_deposit_growth_gbp) over (
                    order by snapshot_date
                    rows between 2 preceding and current row
                ),
                2
            ) as decimal(12, 2)
        ) as rolling_3m_avg_velocity_gbp,
        cast(
            round(
                avg(monthly_deposit_growth_gbp) over (
                    order by snapshot_date
                    rows between 5 preceding and current row
                ),
                2
            ) as decimal(12, 2)
        ) as rolling_6m_avg_velocity_gbp
    from deposit_progress
),

projections as (
    select
        snapshot_date,
        month_start,
        uk_tax_year,
        cumulative_deposit_savings_gbp,
        monthly_deposit_growth_gbp,
        rolling_3m_avg_velocity_gbp,
        rolling_6m_avg_velocity_gbp,

        target_35k_gbp,
        remaining_to_35k_gbp,
        pct_to_35k,
        case
            when remaining_to_35k_gbp = 0 then 0
            when rolling_3m_avg_velocity_gbp > 0
                then cast(ceil(remaining_to_35k_gbp / rolling_3m_avg_velocity_gbp) as integer)
            else null
        end as months_to_35k_target,
        case
            when remaining_to_35k_gbp = 0 then snapshot_date
            when rolling_3m_avg_velocity_gbp > 0
                then cast(
                    snapshot_date + to_months(cast(ceil(remaining_to_35k_gbp / rolling_3m_avg_velocity_gbp) as integer))
                    as date
                )
            else null
        end as projected_35k_date,

        target_63750_gbp,
        remaining_to_63750_gbp,
        pct_to_63750,
        case
            when remaining_to_63750_gbp = 0 then 0
            when rolling_3m_avg_velocity_gbp > 0
                then cast(ceil(remaining_to_63750_gbp / rolling_3m_avg_velocity_gbp) as integer)
            else null
        end as months_to_63750_target,
        case
            when remaining_to_63750_gbp = 0 then snapshot_date
            when rolling_3m_avg_velocity_gbp > 0
                then cast(
                    snapshot_date + to_months(cast(ceil(remaining_to_63750_gbp / rolling_3m_avg_velocity_gbp) as integer))
                    as date
                )
            else null
        end as projected_63750_date
    from velocity
)

select *
from projections
order by snapshot_date
