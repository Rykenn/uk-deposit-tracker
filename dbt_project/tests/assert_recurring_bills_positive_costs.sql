-- Fails if any detected recurring bill has non-positive monthly cost
-- or an annualized cost lower than its estimated monthly cost.
select
    recurring_bill_id,
    merchant_name,
    cadence,
    estimated_monthly_cost_gbp,
    estimated_annual_cost_gbp
from {{ ref('mrt_recurring_bills') }}
where estimated_monthly_cost_gbp <= 0
   or estimated_annual_cost_gbp < estimated_monthly_cost_gbp
