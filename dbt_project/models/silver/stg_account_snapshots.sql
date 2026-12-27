{% if var('data_dir') == '../data/demo' %}
with raw_snapshots as (
    select
        cast(snapshot_date as varchar) as raw_snapshot_date,
        account_name,
        account_type,
        'asset' as asset_class,
        is_house_deposit_eligible,
        balance_gbp
    from {{ ref('account_snapshots') }}
),
{% else %}
with csv_raw as (
    select *
    from read_csv_auto(
        '{{ var("data_dir") }}/account_snapshots.csv',
        header = true,
        all_varchar = true
    )
),

schema_pad as (
    select
        cast(null as varchar) as snapshot_date,
        cast(null as varchar) as account_name,
        cast(null as varchar) as account_type,
        cast('asset' as varchar) as asset_class,
        cast(null as varchar) as is_house_deposit_eligible,
        cast(null as varchar) as balance_gbp
    where false
),

raw_snapshots as (
    select
        cast(snapshot_date as varchar) as raw_snapshot_date,
        account_name,
        account_type,
        coalesce(nullif(lower(trim(asset_class)), ''), 'asset') as asset_class,
        is_house_deposit_eligible,
        balance_gbp
    from (
        select * from schema_pad
        union all by name
        select * from csv_raw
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
        case
            when lower(trim(coalesce(asset_class, 'asset'))) = 'liability' then 'liability'
            else 'asset'
        end as asset_class,
        cast(
            lower(trim(cast(is_house_deposit_eligible as varchar))) in ('true', '1', 'yes')
            and lower(trim(coalesce(asset_class, 'asset'))) != 'liability'
            as boolean
        ) as is_house_deposit_eligible,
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
    asset_class,
    is_house_deposit_eligible,
    balance_gbp
from parsed
