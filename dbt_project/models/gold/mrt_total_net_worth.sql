with by_bucket as (
    select
        snapshot_date,
        month_start,
        uk_tax_year,
        cast(
            round(sum(case when asset_class = 'asset' and is_house_deposit_eligible then balance_gbp else 0 end), 2)
            as decimal(12, 2)
        ) as house_deposit_fund_gbp,
        cast(
            round(sum(case when asset_class = 'asset' and not is_house_deposit_eligible then balance_gbp else 0 end), 2)
            as decimal(12, 2)
        ) as long_term_investments_gbp,
        cast(
            round(sum(case when asset_class = 'asset' then balance_gbp else 0 end), 2)
            as decimal(12, 2)
        ) as total_assets_gbp,
        cast(
            round(sum(case when asset_class = 'liability' then abs(balance_gbp) else 0 end), 2)
            as decimal(12, 2)
        ) as total_liabilities_gbp
    from {{ ref('stg_account_snapshots') }}
    group by snapshot_date, month_start, uk_tax_year
),

with_net_worth as (
    select
        *,
        cast(round(total_assets_gbp - total_liabilities_gbp, 2) as decimal(12, 2)) as total_net_worth_gbp
    from by_bucket
),

final as (
    select
        snapshot_date,
        month_start,
        uk_tax_year,
        house_deposit_fund_gbp,
        long_term_investments_gbp,
        total_assets_gbp,
        total_liabilities_gbp,
        total_net_worth_gbp,
        cast(round(100.0 * house_deposit_fund_gbp / nullif(total_assets_gbp, 0), 2) as decimal(6, 2)) as house_deposit_share_pct,
        cast(round(100.0 * long_term_investments_gbp / nullif(total_assets_gbp, 0), 2) as decimal(6, 2)) as long_term_investments_share_pct,
        cast(
            total_net_worth_gbp - lag(total_net_worth_gbp) over (order by snapshot_date)
            as decimal(12, 2)
        ) as mom_net_worth_change_gbp,
        cast(
            round(
                100.0 * (total_net_worth_gbp - lag(total_net_worth_gbp) over (order by snapshot_date))
                / nullif(lag(total_net_worth_gbp) over (order by snapshot_date), 0),
                2
            ) as decimal(6, 2)
        ) as mom_net_worth_change_pct
    from with_net_worth
)

select *
from final
order by snapshot_date
