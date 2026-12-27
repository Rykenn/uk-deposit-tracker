with schema_pad as (
    select
        '' as "Date",
        '' as "Description",
        '' as "Amount",
        '' as "Category",
        '' as "Extended Details"
    where 1 = 0
),

raw_csv as (
    select *
    from read_csv_auto(
        '{{ var("data_dir") }}/*amex*.csv',
        header = true,
        all_varchar = true,
        quote = '"',
        escape = '"',
        union_by_name = true
    )
),

unioned as (
    select * from raw_csv
    union all by name
    select * from schema_pad
)

select
    "Date" as raw_date,
    "Description" as raw_description,
    "Amount" as raw_amount,
    coalesce("Category", '') as raw_category,
    coalesce("Extended Details", '') as raw_extended_details,
    current_timestamp as _loaded_at
from unioned
