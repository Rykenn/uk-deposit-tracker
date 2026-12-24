with unioned as (
    select
        transaction_id,
        source_system,
        transaction_date,
        transaction_timestamp,
        merchant_name,
        reference,
        payment_type,
        direction,
        amount_gbp,
        currency
    from {{ ref('stg_starling') }}

    union all

    select
        transaction_id,
        source_system,
        transaction_date,
        transaction_timestamp,
        merchant_name,
        reference,
        payment_type,
        direction,
        amount_gbp,
        currency
    from {{ ref('stg_amex') }}
),

tagged as (
    select
        *,
        {{ classify_transfer('source_system', 'merchant_name', 'reference', 'payment_type') }} as transfer_tag
    from unioned
),

transfers_only as (
    select
        transaction_id,
        source_system,
        transaction_date,
        cast(date_trunc('month', transaction_date) as date) as month_start,
        {{ uk_tax_year('transaction_date') }} as uk_tax_year,
        transaction_timestamp,
        merchant_name,
        reference,
        payment_type,
        direction,
        amount_gbp,
        currency,
        transfer_tag,
        case
            when transfer_tag = 'amex_bill_repayment' then 'amex'
            when transfer_tag = 'amex_payment_credit' then 'amex_credit_leg'
            when transfer_tag = 'tembo_transfer' then 'tembo_lisa'
            when transfer_tag = 'trading212_transfer'
                 and (
                     lower(reference) like '%stock%'
                     or lower(reference) like '%s&s%'
                     or lower(reference) like '%shares%'
                 )
                then 't212_stocks_isa'
            when transfer_tag = 'trading212_transfer'
                 and lower(reference) like '%cash%'
                then 't212_cash_isa'
            when transfer_tag = 'trading212_transfer'
                then 't212_isa'
            when transfer_tag = 'internal_space_transfer' then 'starling_savings_space'
        end as transfer_destination,
        (transfer_tag = 'tembo_transfer' and direction = 'OUT') as is_lisa_contribution,
        (transfer_tag in ('tembo_transfer', 'trading212_transfer') and direction = 'OUT') as is_isa_contribution,
        (transfer_tag = 'trading212_transfer' and direction = 'IN') as is_flexible_isa_withdrawal,
        (transfer_tag != 'amex_payment_credit') as is_primary_transfer_leg
    from tagged
    where transfer_tag != 'none'
)

select * from transfers_only
