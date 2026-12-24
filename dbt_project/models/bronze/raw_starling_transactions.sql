select
    feed_item_uid,
    transaction_time,
    settlement_time,
    counter_party_name,
    reference,
    source,
    direction,
    amount_minor_units,
    currency,
    spending_category,
    status,
    current_timestamp as _loaded_at
from read_json_auto('{{ var("data_dir") }}/*starling*transactions*.json')
