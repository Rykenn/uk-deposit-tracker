with source_data as (
    select
        cast(strptime(trim(raw_date), '%d/%m/%Y') as date) as transaction_date,
        trim(raw_description) as merchant_name,
        cast(replace(trim(raw_amount), ',', '') as decimal(12, 2)) as raw_amount_gbp,
        trim(coalesce(raw_category, '')) as raw_category,
        trim(coalesce(raw_extended_details, '')) as merchant_details
    from {{ ref('raw_amex_transactions') }}
),

numbered as (
    select
        transaction_date,
        merchant_name,
        raw_amount_gbp,
        raw_category,
        merchant_details,
        row_number() over (
            partition by transaction_date, merchant_name, raw_amount_gbp
            order by merchant_name
        ) as occurrence_num
    from source_data
),

normalized as (
    select
        'amex_' || md5(
            cast(transaction_date as varchar)
            || '|' || merchant_name
            || '|' || cast(raw_amount_gbp as varchar)
            || '|' || cast(occurrence_num as varchar)
        ) as transaction_id,
        'amex' as source_system,
        transaction_date,
        cast(transaction_date as timestamp) as transaction_timestamp,
        case
            when lower(merchant_name) like 'paypal *%'
                then 'PayPal · ' || trim(
                    regexp_replace(
                        regexp_replace(merchant_name, '(?i)^paypal\s*\*\s*', ''),
                        '\s+\d{8,}$',
                        ''
                    )
                )
            else merchant_name
        end as merchant_name,
        '' as reference,
        'AMEX_CARD' as payment_type,
        case
            when raw_amount_gbp > 0 then 'OUT'
            else 'IN'
        end as direction,
        raw_amount_gbp,
        -- UK Amex exports report charges as positive and credits/payments as negative.
        -- Flip signs so expenses are negative and refunds/credits are positive (matching Starling).
        cast(round(-1.0 * raw_amount_gbp, 2) as decimal(12, 2)) as amount_gbp,
        case
            when (raw_amount_gbp > 0 and (-1.0 * raw_amount_gbp) < 0)
              or (raw_amount_gbp < 0 and (-1.0 * raw_amount_gbp) > 0)
              or (raw_amount_gbp = 0 and (-1.0 * raw_amount_gbp) = 0)
            then 'valid'
            else 'invalid'
        end as amex_sign_check,
        'GBP' as currency,
        coalesce(nullif(raw_category, ''), 'AMEX') as source_category,
        merchant_details,
        'SETTLED' as status
    from numbered
)

select * from normalized
