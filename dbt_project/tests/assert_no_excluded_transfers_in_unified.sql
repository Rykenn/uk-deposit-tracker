-- Fails if any Amex repayment, internal Savings Space transfer, Tembo transfer,
-- or Trading 212 transfer leaked into active spending (silver.int_unified_transactions).
select
    transaction_id,
    source_system,
    merchant_name,
    reference,
    payment_type,
    transfer_tag
from {{ ref('int_unified_transactions') }}
where transfer_tag != 'none'
   or lower(merchant_name) like '%american exp%'
   or lower(merchant_name) like '%payment received%'
   or lower(merchant_name) like '%tembo%'
   or lower(merchant_name) like '%trading 212%'
   or lower(merchant_name) like '%trading212%'
   or lower(merchant_name) like '%safe space%'
   or lower(reference) like '%t212%'
   or upper(payment_type) = 'INTERNAL_TRANSFER'
