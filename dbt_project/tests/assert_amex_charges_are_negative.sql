-- Fails if any Amex charge (positive in raw UK Amex CSV) was not inverted to a negative expense.
select
    transaction_id,
    transaction_date,
    merchant_name,
    raw_amount_gbp,
    amount_gbp
from {{ ref('stg_amex') }}
where (raw_amount_gbp > 0 and amount_gbp >= 0)
   or (raw_amount_gbp < 0 and amount_gbp <= 0)
   or amount_gbp != round(-1.0 * raw_amount_gbp, 2)
