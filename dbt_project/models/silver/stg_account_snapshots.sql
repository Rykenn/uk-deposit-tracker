{% if var('data_dir') == '../data/demo' %}
with raw_snapshots as (
    select
        snapshot_date,
        account_name,
        account_type,
        is_house_deposit_eligible,
        balance_gbp
    from {{ ref('account_snapshots') }}
)
{% else %}
with raw_snapshots as (
    select
        snapshot_date,
        account_name,
        account_type,
        is_house_deposit_eligible,
        balance_gbp
    from read_csv_auto('{{ var("data_dir") }}/account_snapshots.csv', header = true)
)
{% endif %}

select
    cast(snapshot_date as date) as snapshot_date,
    cast(date_trunc('month', cast(snapshot_date as date)) as date) as month_start,
    {{ uk_tax_year("cast(snapshot_date as date)") }} as uk_tax_year,
    trim(account_name) as account_name,
    trim(account_type) as account_type,
    cast(is_house_deposit_eligible as boolean) as is_house_deposit_eligible,
    cast(balance_gbp as decimal(12, 2)) as balance_gbp
from raw_snapshots
