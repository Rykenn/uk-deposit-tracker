{% macro uk_tax_year(date_expr) -%}
    case
        when extract(month from {{ date_expr }}) > 4
          or (extract(month from {{ date_expr }}) = 4 and extract(day from {{ date_expr }}) >= 6)
        then cast(extract(year from {{ date_expr }}) as varchar)
             || '/'
             || right(cast(extract(year from {{ date_expr }}) + 1 as varchar), 2)
        else cast(extract(year from {{ date_expr }}) - 1 as varchar)
             || '/'
             || right(cast(extract(year from {{ date_expr }}) as varchar), 2)
    end
{%- endmacro %}
