{% macro classify_transfer(source_system_col, merchant_col, reference_col, payment_type_col) -%}
    case
        when {{ source_system_col }} = 'starling'
             and (
                 lower(coalesce({{ merchant_col }}, '')) like '%american exp%'
                 or lower(coalesce({{ reference_col }}, '')) like '%amex%'
             )
            then 'amex_bill_repayment'
        when {{ source_system_col }} = 'amex'
             and (
                 lower(coalesce({{ merchant_col }}, '')) like '%payment received%'
                 or lower(coalesce({{ merchant_col }}, '')) like '%direct debit payment%'
             )
            then 'amex_payment_credit'
        when {{ source_system_col }} = 'starling'
             and (
                 upper(coalesce({{ payment_type_col }}, '')) = 'INTERNAL_TRANSFER'
                 or lower(coalesce({{ merchant_col }}, '')) like '%safe space%'
                 or lower(coalesce({{ merchant_col }}, '')) like '%space%'
                 or lower(coalesce({{ reference_col }}, '')) like '%savings space%'
             )
            then 'internal_space_transfer'
        when {{ source_system_col }} = 'starling'
             and (
                 lower(coalesce({{ merchant_col }}, '')) like '%tembo%'
                 or lower(coalesce({{ reference_col }}, '')) like '%tembo%'
             )
            then 'tembo_transfer'
        when {{ source_system_col }} = 'starling'
             and (
                 lower(coalesce({{ merchant_col }}, '')) like '%trading 212%'
                 or lower(coalesce({{ merchant_col }}, '')) like '%trading212%'
                 or lower(coalesce({{ reference_col }}, '')) like '%t212%'
                 or lower(coalesce({{ reference_col }}, '')) like '%trading 212%'
                 or lower(coalesce({{ reference_col }}, '')) like '%trading212%'
             )
            then 'trading212_transfer'
        else 'none'
    end
{%- endmacro %}
