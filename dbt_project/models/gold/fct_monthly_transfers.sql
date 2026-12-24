with primary_transfers as (
    select *
    from {{ ref('int_transfers') }}
    where is_primary_transfer_leg
),

monthly_transfers as (
    select
        month_start,
        uk_tax_year,
        transfer_tag,
        transfer_destination,
        count(*) as transfer_count,
        cast(round(abs(sum(case when amount_gbp < 0 then amount_gbp else 0 end)), 2) as decimal(12, 2)) as total_outflow_gbp,
        cast(round(sum(case when amount_gbp > 0 then amount_gbp else 0 end), 2) as decimal(12, 2)) as total_inflow_gbp,
        cast(round(-1.0 * sum(amount_gbp), 2) as decimal(12, 2)) as net_outflow_gbp,
        bool_or(is_lisa_contribution) as is_lisa_contribution,
        bool_or(is_isa_contribution) as is_isa_contribution
    from primary_transfers
    group by
        month_start,
        uk_tax_year,
        transfer_tag,
        transfer_destination
)

select *
from monthly_transfers
order by month_start, transfer_tag, transfer_destination
