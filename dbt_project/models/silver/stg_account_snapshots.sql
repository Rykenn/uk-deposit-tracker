{% if var('data_dir') == '../data/demo' %}
with raw_snapshots as (
    select
        cast(snapshot_date as varchar) as raw_snapshot_date,
        account_name,
        account_type,
        is_house_deposit_eligible,
        balance_gbp
    from {{ ref('account_snapshots') }}
),
{% else %}
with raw_snapshots as (
    select
        cast(snapshot_date as varchar) as raw_snapshot_date,
        account_name,
        account_type,
        is_house_deposit_eligible,
        balance_gbp
    from read_csv_auto(
        '{{ var("data_dir") }}/account_snapshots.csv',
        header = true,
        all_varchar = true
    )
),
{% endif %}

parsed as (
    select
        coalesce(
            try_cast(trim(raw_snapshot_date) as date),
            cast(try_strptime(trim(raw_snapshot_date), '%d/%m/%Y') as date),
            cast(try_strptime(trim(raw_snapshot_date), '%d-%m-%Y') as date),
            cast(try_strptime(trim(raw_snapshot_date), '%Y/%m/%d') as date)
        ) as snapshot_date,
        trim(account_name) as account_name,
        trim(account_type) as account_type,
        cast(lower(trim(cast(is_house_deposit_eligible as varchar))) in ('true', '1', 'yes') as boolean) as is_house_deposit_eligible,
        cast(replace(replace(trim(cast(balance_gbp as varchar)), '£', ''), ',', '') as decimal(12, 2)) as balance_gbp
    from raw_snapshots
    where trim(coalesce(raw_snapshot_date, '')) != ''
)

select
    snapshot_date,
    cast(date_trunc('month', snapshot_date) as date) as month_start,
    {{ uk_tax_year('snapshot_date') }} as uk_tax_year,
    account_name,
    account_type,
    is_house_deposit_eligible,
    balance_gbp
from parsed
