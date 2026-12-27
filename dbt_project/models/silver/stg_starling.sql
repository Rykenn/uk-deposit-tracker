with source_data as (
    select *
    from {{ ref('raw_starling_transactions') }}
),

cleaned as (
    select
        'starling_' || trim(cast(feed_item_uid as varchar)) as transaction_id,
        'starling' as source_system,
        cast(cast(transaction_time as timestamp) as date) as transaction_date,
        cast(transaction_time as timestamp) as transaction_timestamp,
        case
            when lower(trim(coalesce(counter_party_name, ''))) like '%paypal%'
                 and trim(coalesce(reference, '')) != ''
                then 'PayPal · ' || trim(
                    regexp_replace(
                        regexp_replace(trim(reference), '(?i)^paypal\s*\*\s*', ''),
                        '\s+\d{8,}$',
                        ''
                    )
                )
            else trim(coalesce(counter_party_name, 'UNKNOWN'))
        end as merchant_name,
        trim(coalesce(reference, '')) as reference,
        upper(trim(coalesce(source, 'UNKNOWN'))) as payment_type,
        upper(trim(coalesce(direction, 'OUT'))) as direction,
        cast(
            round(
                (cast(amount_minor_units as decimal(12, 2)) / 100.0)
                * case when upper(trim(direction)) = 'OUT' then -1.0 else 1.0 end,
                2
            ) as decimal(12, 2)
        ) as amount_gbp,
        upper(trim(coalesce(currency, 'GBP'))) as currency,
        upper(trim(coalesce(spending_category, 'UNCATEGORISED'))) as source_category,
        '' as merchant_details,
        upper(trim(coalesce(status, 'SETTLED'))) as status
    from source_data
    where upper(trim(coalesce(status, 'SETTLED'))) = 'SETTLED'
)

select * from cleaned
