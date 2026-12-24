-- Fails if UK LISA (£4,000) or total ISA (£20,000) remaining allowances fall outside valid bounds.
select
    snapshot_date,
    uk_tax_year,
    lisa_contributed_tax_year_gbp,
    lisa_allowance_remaining_gbp,
    total_isa_contributed_tax_year_gbp,
    total_isa_allowance_remaining_gbp
from {{ ref('mrt_house_deposit_tracker') }}
where lisa_allowance_remaining_gbp < 0
   or lisa_allowance_remaining_gbp > {{ var('uk_lisa_annual_allowance_gbp') }}
   or total_isa_allowance_remaining_gbp < 0
   or total_isa_allowance_remaining_gbp > {{ var('uk_isa_annual_allowance_gbp') }}
   or total_isa_contributed_tax_year_gbp < lisa_contributed_tax_year_gbp
