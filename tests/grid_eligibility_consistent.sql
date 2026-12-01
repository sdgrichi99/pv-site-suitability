-- Le superfici idonee non superano quelle disponibili e le quote stanno tra 0 e 1.
-- La terra italiana e' contata a pixel di 100 m e puo' superare l'area geometrica della cella di
-- qualche pixel di bordo (nei dati attuali al massimo lo 0,4%): si tollera l'1% dell'area.
select grid_id
from {{ ref('grid_eligibility') }}
where
    pv_eligible_km2 > land_km2 - protected_km2 + 0.01
    or wind_eligible_km2 > land_km2 - protected_km2 + 0.01
    or protected_km2 > land_km2 + 0.01
    or land_km2 > cell_area_km2 * 1.01
    or pv_eligible_fraction not between 0 and 1
    or wind_eligible_fraction not between 0 and 1
    or mean_slope_deg not between 0 and 90
