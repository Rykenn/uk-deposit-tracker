-- Fails if mrt_house_deposit_tracker includes any ineligible account or liability.
with expected_eligible as (
    select
        snapshot_date,
        cast(round(sum(balance_gbp), 2) as decimal(12, 2)) as expected_deposit_gbp
    from {{ ref('stg_account_snapshots') }}
    where is_house_deposit_eligible = true
      and asset_class = 'asset'
    group by snapshot_date
)

select
    t.snapshot_date,
    t.house_deposit_balance_gbp,
    e.expected_deposit_gbp
from {{ ref('mrt_house_deposit_tracker') }} as t
inner join expected_eligible as e
    on t.snapshot_date = e.snapshot_date
where t.house_deposit_balance_gbp != e.expected_deposit_gbp
