with eligible_snapshots as (
    -- Only include house-deposit-eligible asset accounts (Tembo LISA + T212 Cash ISA + any custom deposit-eligible savings).
    -- Excludes long-term investments (e.g. T212 Stocks & Shares ISA, pensions) and all liabilities.
    select
        snapshot_date,
        month_start,
        uk_tax_year,
        cast(round(sum(case when account_name = 'tembo_lisa' then balance_gbp else 0 end), 2) as decimal(12, 2)) as tembo_lisa_balance_gbp,
        cast(round(sum(case when account_name = 't212_cash_isa' then balance_gbp else 0 end), 2) as decimal(12, 2)) as t212_cash_isa_balance_gbp,
        cast(round(sum(case when account_name not in ('tembo_lisa', 't212_cash_isa') then balance_gbp else 0 end), 2) as decimal(12, 2)) as other_deposit_eligible_gbp,
        cast(round(sum(balance_gbp), 2) as decimal(12, 2)) as house_deposit_balance_gbp
    from {{ ref('stg_account_snapshots') }}
    where is_house_deposit_eligible = true
      and asset_class = 'asset'
    group by snapshot_date, month_start, uk_tax_year
),

isa_transfers as (
    select
        transaction_date,
        uk_tax_year,
        case
            when is_lisa_contribution then abs(amount_gbp)
            else 0.00
        end as lisa_contribution_gbp,
        -- Trading 212 Flexible ISA withdrawals restore T212 ISA allowance,
        -- but never reduce non-flexible Tembo LISA usage.
        case
            when transfer_tag = 'trading212_transfer' and is_isa_contribution then abs(amount_gbp)
            when transfer_tag = 'trading212_transfer' and is_flexible_isa_withdrawal then -1.0 * abs(amount_gbp)
            else 0.00
        end as t212_net_contribution_gbp
    from {{ ref('int_transfers') }}
    where is_primary_transfer_leg
      and (is_isa_contribution or is_flexible_isa_withdrawal)
),

tax_year_allowances as (
    -- Cumulative UK tax-year contributions (6 Apr - 5 Apr) up to each snapshot_date
    select
        e.snapshot_date,
        cast(
            round(
                coalesce(sum(t.lisa_contribution_gbp), 0),
                2
            ) as decimal(12, 2)
        ) as lisa_contributed_tax_year_gbp,
        cast(
            round(
                coalesce(sum(t.lisa_contribution_gbp), 0)
                + greatest(0.00, coalesce(sum(t.t212_net_contribution_gbp), 0)),
                2
            ) as decimal(12, 2)
        ) as total_isa_contributed_tax_year_gbp
    from eligible_snapshots as e
    left join isa_transfers as t
        on t.uk_tax_year = e.uk_tax_year
        and t.transaction_date <= e.snapshot_date
    group by e.snapshot_date
),

final as (
    select
        e.snapshot_date,
        e.month_start,
        e.uk_tax_year,
        e.tembo_lisa_balance_gbp,
        e.t212_cash_isa_balance_gbp,
        e.other_deposit_eligible_gbp,
        e.house_deposit_balance_gbp,

        cast({{ var('deposit_target_1_gbp') }} as decimal(12, 2)) as target_35k_gbp,
        cast(greatest(0.00, {{ var('deposit_target_1_gbp') }} - e.house_deposit_balance_gbp) as decimal(12, 2)) as remaining_to_35k_gbp,
        cast(round(100.0 * e.house_deposit_balance_gbp / {{ var('deposit_target_1_gbp') }}, 2) as decimal(6, 2)) as pct_to_35k,
        (e.house_deposit_balance_gbp >= {{ var('deposit_target_1_gbp') }}) as is_35k_target_reached,

        cast({{ var('deposit_target_2_gbp') }} as decimal(12, 2)) as target_63750_gbp,
        cast(greatest(0.00, {{ var('deposit_target_2_gbp') }} - e.house_deposit_balance_gbp) as decimal(12, 2)) as remaining_to_63750_gbp,
        cast(round(100.0 * e.house_deposit_balance_gbp / {{ var('deposit_target_2_gbp') }}, 2) as decimal(6, 2)) as pct_to_63750,
        (e.house_deposit_balance_gbp >= {{ var('deposit_target_2_gbp') }}) as is_63750_target_reached,

        a.lisa_contributed_tax_year_gbp,
        cast({{ var('uk_lisa_annual_allowance_gbp') }} as decimal(12, 2)) as lisa_allowance_limit_gbp,
        cast(
            greatest(0.00, {{ var('uk_lisa_annual_allowance_gbp') }} - a.lisa_contributed_tax_year_gbp)
            as decimal(12, 2)
        ) as lisa_allowance_remaining_gbp,

        a.total_isa_contributed_tax_year_gbp,
        cast({{ var('uk_isa_annual_allowance_gbp') }} as decimal(12, 2)) as total_isa_allowance_limit_gbp,
        cast(
            greatest(0.00, {{ var('uk_isa_annual_allowance_gbp') }} - a.total_isa_contributed_tax_year_gbp)
            as decimal(12, 2)
        ) as total_isa_allowance_remaining_gbp
    from eligible_snapshots as e
    inner join tax_year_allowances as a
        on e.snapshot_date = a.snapshot_date
)

select *
from final
order by snapshot_date
