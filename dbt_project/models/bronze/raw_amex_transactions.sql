select
    "Date" as raw_date,
    "Description" as raw_description,
    "Amount" as raw_amount,
    coalesce("Category", '') as raw_category,
    current_timestamp as _loaded_at
from read_csv_auto(
    '{{ var("data_dir") }}/*amex*.csv',
    header = true,
    all_varchar = true,
    quote = '"',
    escape = '"',
    union_by_name = true
)
