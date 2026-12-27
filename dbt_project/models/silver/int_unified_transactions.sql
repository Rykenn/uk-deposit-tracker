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
        currency,
        source_category,
        merchant_details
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
        currency,
        source_category,
        merchant_details
    from {{ ref('stg_amex') }}
),

tagged as (
    select
        *,
        {{ classify_transfer('source_system', 'merchant_name', 'reference', 'payment_type') }} as transfer_tag
    from unioned
),

active_cashflow as (
    -- Explicitly exclude Amex bill repayments, internal Savings Space transfers,
    -- Tembo LISA transfers, and Trading 212 ISA transfers so they appear in
    -- gold.fct_monthly_transfers rather than inflating monthly spending.
    select *
    from tagged
    where transfer_tag not in (
        'amex_bill_repayment',
        'amex_payment_credit',
        'internal_space_transfer',
        'tembo_transfer',
        'trading212_transfer'
    )
),

category_rules_all as (
    select
        lower(trim(keyword)) as keyword,
        trim(category) as category,
        cast(priority as integer) as priority
    from {{ ref('category_rules') }}

    union all

    select
        lower(trim(keyword)) as keyword,
        trim(category) as category,
        cast(priority as integer) as priority
    from read_csv_auto(
        '{{ var("data_dir") }}/custom_category_rules.csv',
        header = true,
        all_varchar = true
    )
    where trim(coalesce(keyword, '')) != ''
),

categorised as (
    select
        tx.transaction_id,
        tx.source_system,
        tx.transaction_date,
        cast(date_trunc('month', tx.transaction_date) as date) as month_start,
        {{ uk_tax_year('tx.transaction_date') }} as uk_tax_year,
        tx.transaction_timestamp,
        tx.merchant_name,
        tx.reference,
        tx.payment_type,
        tx.direction,
        tx.amount_gbp,
        tx.currency,
        tx.source_category,
        tx.merchant_details,
        tx.transfer_tag,
        case
            -- 1. Income detection (BACS / interest / Starling INCOME / income rule)
            when tx.amount_gbp > 0
                 and (
                     coalesce(rules.category, 'uncategorised') = 'income'
                     or tx.payment_type in ('DIRECT_CREDIT', 'NOSTRO_DEPOSIT')
                     or (tx.source_system = 'starling' and tx.source_category = 'INCOME')
                 )
                then 'income'
            -- 2. Disambiguate supermarket petrol stations via Amex's Category column
            --    (e.g. "Sainsbury's" tagged "General Purchases-Fuel" -> transport, not groceries)
            when tx.source_system = 'amex'
                 and (
                     lower(tx.source_category) like '%fuel%'
                     or lower(tx.source_category) like '%parking%'
                 )
                then 'transport'
            -- 3. Explicit custom & seed merchant keyword rules
            when rules.category is not null
                then rules.category
            -- 4. Fallback to high-confidence Amex source categories when no keyword rule matched
            when tx.source_system = 'amex' and lower(tx.source_category) like '%grocer%'
                then 'groceries'
            when tx.source_system = 'amex'
                 and (
                     lower(tx.source_category) like '%restaurant%'
                     or lower(tx.source_category) like '%bars & caf%'
                 )
                then 'dining'
            when tx.source_system = 'amex' and lower(tx.source_category) like 'travel-%'
                then 'transport'
            else 'uncategorised'
        end as category,
        case
            when tx.amount_gbp < 0 then 'expense'
            when coalesce(rules.category, 'uncategorised') = 'income'
                 or tx.payment_type in ('DIRECT_CREDIT', 'NOSTRO_DEPOSIT')
                 or (tx.source_system = 'starling' and tx.source_category = 'INCOME')
                then 'income'
            else 'refund_or_credit'
        end as cashflow_type
    from active_cashflow as tx
    left join category_rules_all as rules
        on lower(tx.merchant_name) like '%' || rules.keyword || '%'
        or (
            lower(tx.reference) like '%' || rules.keyword || '%'
            and rules.keyword != 'paypal'
        )
    qualify row_number() over (
        partition by tx.transaction_id
        order by
            -- Treat a blanket 'paypal' rule as lowest-priority fallback so specific
            -- underlying PayPal merchants (e.g. ebay, halfords, steam) always win.
            case when rules.keyword = 'paypal' then 9000 else coalesce(rules.priority, 9999) end asc,
            length(coalesce(rules.keyword, '')) desc
    ) = 1
)

select * from categorised
