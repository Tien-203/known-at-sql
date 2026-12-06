select sum(f.qty * d.multiplier) as total
from {{ source('facts', 'inventory') }} f
join {{ source('dims', 'inventory') }} d using (sku)
