# Census data (placeholder)

This folder holds no data. It is a prompt to create a `census` folder in [your own data folder](../README.md#your-own-data-folder) and fill it with downloads for your service area:

```text
census/
├── census_csv/   tables, as downloaded (CSV, CSV.GZ or ZIP)
└── census_shp/   TIGER/Line shapefiles of 2020 blocks, extracted (tl_*_*_tabblock20.shp and sidecars)
```

## Title VI monitoring

For native block groups, use a separate folder with **ACS 2019–2023 five-year B03002** and **2023 TIGER/Line block groups**. The classifier and pre-service review can read these files directly. See [downloads and commands](../../PLANNING_RUNNER.md#native-block-groups-for-title-vi-monitoring).

## What to download for general coverage

The scripts find each table by the code in its file name, so keep the original names.

| Data | Table | Source |
|---|---|---|
| Block shapefiles, one per state | `tl_*_*_tabblock20` | [TIGER/Line shapefiles](https://www.census.gov/cgi-bin/geo/shapefiles/index.php) |
| Population, by block | P1 | [data.census.gov](https://data.census.gov/table) |
| Households, by block | H9 | data.census.gov |
| Race and ethnicity | P9 | data.census.gov |
| Household income | B19001 | data.census.gov |
| Language spoken at home | C16001 | data.census.gov |
| Vehicles available | B08201 | data.census.gov |
| Age and sex | B01001 | data.census.gov |
| Commuting (tract level only) | S0801 | data.census.gov |
| Jobs, one file per state | LODES WAC, `S000`, `JT00` | [LEHD](https://lehd.ces.census.gov/data/) |

You may not need every table. [Prepare Census data for coverage](../../PLANNING_RUNNER.md#prepare-census-data-for-coverage) covers which ones coverage depends on.

## Where to use it

- **Planning runner:** set `census_csv` and `census_shp` in `planning_settings/input_paths.txt`, and list your counties in `planning_settings/county_fips.txt`.
- **Standalone scripts:** set the input folders in `uscensus_tiger_join_gpd.py` or `uscensus_tiger_join_arcpy.py`, in [`scripts/national_data_tools/`](../../scripts/national_data_tools/).

To see what the downloads look like, browse the small DC-area samples in [`tests/fixtures/census/`](../../tests/fixtures/census/).
