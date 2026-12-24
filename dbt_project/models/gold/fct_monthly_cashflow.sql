with active_tx as (
    select *
    from {{ ref('int_unified_transactions') }}
),

monthly as (
    select
        month_start,
        cast(round(sum(case when cashflow_type = 'income' then amount_gbp else 0 end), 2) as decimal(12, 2)) as total_income_gbp,
        cast(round(abs(sum(case when amount_gbp < 0 then amount_gbp else 0 end)), 2) as decimal(12, 2)) as gross_spending_gbp,
        cast(round(sum(case when cashflow_type = 'refund_or_credit' then amount_gbp else 0 end), 2) as decimal(12, 2)) as refunds_gbp,
        cast(
            round(
                abs(sum(case when amount_gbp < 0 then amount_gbp else 0 end))
                - sum(case when cashflow_type = 'refund_or_credit' then amount_gbp else 0 end),
                2
            ) as decimal(12, 2)
        ) as net_spending_gbp,
        cast(round(sum(amount_gbp), 2) as decimal(12, 2)) as net_cashflow_gbp,
        cast(
            round(
                100.0 * sum(amount_gbp)
                / nullif(sum(case when cashflow_type = 'income' then amount_gbp else 0 end), 0),
                2
            ) as decimal(6, 2)
        ) as savings_rate_pct,
        cast(round(-1.0 * sum(case when category = 'groceries' then amount_gbp else 0 end), 2) as decimal(12, 2)) as groceries_gbp,
        cast(round(-1.0 * sum(case when category = 'transport' then amount_gbp else 0 end), 2) as decimal(12, 2)) as transport_gbp,
        cast(round(-1.0 * sum(case when category = 'dining' then amount_gbp else 0 end), 2) as decimal(12, 2)) as dining_gbp,
        cast(round(-1.0 * sum(case when category = 'track/gym' then amount_gbp else 0 end), 2) as decimal(12, 2)) as track_gym_gbp,
        cast(round(-1.0 * sum(case when category = 'subscriptions' then amount_gbp else 0 end), 2) as decimal(12, 2)) as subscriptions_gbp,
        cast(round(-1.0 * sum(case when category = 'housing_bills' then amount_gbp else 0 end), 2) as decimal(12, 2)) as housing_bills_gbp,
        cast(round(-1.0 * sum(case when category = 'shopping' then amount_gbp else 0 end), 2) as decimal(12, 2)) as shopping_gbp,
        cast(round(-1.0 * sum(case when category = 'uncategorised' then amount_gbp else 0 end), 2) as decimal(12, 2)) as uncategorised_gbp,
        count(*) as transaction_count
    from active_tx
    group by month_start
)

select *
from monthly
order by month_start
