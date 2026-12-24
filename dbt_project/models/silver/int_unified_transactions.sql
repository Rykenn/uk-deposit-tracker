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
        source_category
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
        source_category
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

{% if var('data_dir') == '../data/demo' %}
category_rules_all as (
    select
        lower(trim(keyword)) as keyword,
        trim(category) as category,
        cast(priority as integer) as priority
    from {{ ref('category_rules') }}
),
{% else %}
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
{% endif %}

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
        tx.transfer_tag,
        case
            when tx.amount_gbp > 0
                 and (
                     coalesce(rules.category, 'uncategorised') = 'income'
                     or tx.payment_type in ('DIRECT_CREDIT', 'NOSTRO_DEPOSIT')
                     or (tx.source_system = 'starling' and tx.source_category = 'INCOME')
                 )
                then 'income'
            else coalesce(rules.category, 'uncategorised')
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
        or lower(tx.reference) like '%' || rules.keyword || '%'
    qualify row_number() over (
        partition by tx.transaction_id
        order by coalesce(rules.priority, 9999) asc, length(coalesce(rules.keyword, '')) desc
    ) = 1
)

select * from categorised
