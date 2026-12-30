# Comparing schedule alternatives

Run this synthetic example from the repository root with Python and openpyxl.

```sh
python scripts/operations_tools/schedule_replay.py --input tests/fixtures/schedule_replay --output example.xlsx --fleet-limit 1
```

In Jupyter, edit the configuration in the script and use `%run`, or call
`main(["--input", "tests/fixtures/schedule_replay", "--output", "example.xlsx"])`
after importing the function. Choose a fresh workbook name on every run.

## Read the example

The current trip takes 20 scheduled minutes. It took 20 and 28 minutes on
the two days with complete stop profiles. Its return has a five-minute gap and needs all five
minutes to turn around. On the slower day it starts eight minutes late.
The recovery option moves the return three minutes later. It now starts
five minutes late, which counts as on time under the inclusive default.

| Option | Buses | Run min | Layover min | Total min | Modeled terminal OTP |
| --- | ---: | ---: | ---: | ---: | ---: |
| current | 1 | 30 | 5 | 35 | 50% |
| extension | 2 | 36 | 0 | 36 | 75% |
| recovery | 1 | 30 | 8 | 38 | 75% |

The extension allocates three minutes to each new leg. Its assumed travel
time is four minutes each way. Try changing each assumed value to six and
run again. This tests a slower alignment without changing the timetable.

## Use your own files

Copy the two planning CSVs into a folder with TIDES trips_performed.csv
and stop_visits.csv. Keep the column headings. Supply local ISO timestamps
with dates, including the correct following calendar date after midnight.
Visits match by service_date and trip_id_performed. The script reads dates
as YYYY-MM-DD, YYYYMMDD or M/D/YYYY across the input files. For example,
1/5/2026 and 2026-01-05 refer to the same day. Check scheduled trip IDs
against the active GTFS release before mapping them to planning slots.

In sources.csv, a slot identifies a comparable scheduled trip. Map its route
and scheduled ID for each inclusive service-date range. Use additional rows
for changes of signup and disjoint seasonal windows. Source sequences must
mean the same thing across the selected dates. Separate the runs if they
change. A performed trip can map to only one slot. The script rejects a
performed ID shared on the same date by a mapped trip and a trip outside
the mapping, since either could own the stop visits.

In plans.csv, repeat every slot in every option, in the same period. Use a
unique slot name across periods. Each row is a segment in travel order.

| Field | Meaning |
| --- | --- |
| option, period, slot | Alternative, independent fleet period and trip identifier. The baseline defaults to current. |
| sequence | Consecutive segment number starting at 1 within the trip. |
| start_min | Trip departure in minutes from service midnight, repeated on every segment. Use 1500 for 01:00 on the next day. |
| origin, destination | Terminal or timepoint IDs. Adjacent endpoints must agree. |
| run_min, miles | Scheduled minutes and optional distance for scheduled speed. |
| from_seq, to_seq | Observed TIDES trip_stop_sequence values. Start at actual departure. |
| end_event | Use departure at an intermediate point to include dwell or arrival at the historical endpoint. |
| adjust_min | Signed change to observed travel time for a revised leg, applied only in the model. |
| assumed_min | Fixed duration for a new leg. Leave both sequences, end_event and adjust_min blank. |
| next_slot | Optional column. When present, repeat the following trip ID on every segment. Blank ends the chain. |

Within each option and slot, historical intervals must follow travel order
without overlapping. Intervals 1–2 and 2–3 can share an endpoint. Using
1–2 followed by 1–3 would count the first interval twice, even if an
assumed leg separates the two rows.

Omit the next_slot column for automatic pairing. The script reuses the most
recent eligible arrival at the same terminal. For fixed pairings it checks the
terminal, minimum turn and uniqueness of each return. To test a fixed pairing
in this example, append next_slot to the header, add back to the two outbound
rows of current and recovery, and leave all remaining values blank. Trying
that link on extension fails because only two minutes remain for the turn.

## Interpret the results

- **By period** shows the number of vehicle chains (PVR), excess over the
  optional fleet limit, and running plus paired layover minutes. No vehicle
  crosses periods. Costs exclude deadhead, pull-outs, pull-ins, operator
  rules and time after an unpaired trip. Review the links before budgeting.
- **By trip** reports the number, median and P85 of actual end-to-end
  runtimes as well as modeled percentiles. The observed values describe the
  historical trip, even when the proposed alignment changes. The modeled
  values include adjustments and assumed legs. They exclude initial delay
  and holds. Each terminal has equal weight in period OTP.
- **By segment** uses every valid observed pair of stop timestamps before
  any adjustment. Assumed legs have zero observations and blank coverage.
  Changes compare unique endpoint pairs within a slot. Unmatched or repeated
  pairs stay blank.
- **Coverage** shows the number of days represented by each historical slot,
  duplicate days excluded from sampling, valid whole trips and complete
  profiles available for replay. A missing observation has no assigned cause.
- **Settings** records effective options. The adjacent run log also records
  the script configuration.

OTP values are fractions. The model holds early departures, weights each
segment endpoint equally for timepoint OTP, and reports starts separately.
Each chain starts with the configured initial delay. The model carries late
minutes beyond usable recovery into the return. Each observed profile has
equal weight within its slot. Successive trips are independent, so shared
traffic delays across trips may be understated. Test sensitivity to starting
delay, turn time and new-leg assumptions. The tool evaluates supplied plans.
It does not optimize timetables or produce final blocks.


## How missing observations affect the calculations

Each sample serves a different purpose. The example's outbound slot illustrates
all three. January 7 has an 18-minute first interval and no recorded trip end.
January 8 maps two records to one slot, so both are excluded. January 9 has a
32-minute whole trip with no stop observations.

| Sample | Valid observations | Median | P85 |
| --- | ---: | ---: | ---: |
| Actual whole trip | 3 | 28 min | 30.8 min |
| First interval | 3 | 10 min | 15.6 min |
| Complete profiles, current plan | 2 | 24 min | 26.8 min |

Whole-trip samples require both `actual_trip_start` and `actual_trip_end`
in trips_performed.csv. Missing columns leave the observed count at zero
and percentiles blank. Stop visits are sampled independently. Blank,
malformed or incompatible timestamps and nonpositive durations provide no
sample. Duplicate visit sequences invalidate the affected interval endpoints.
The script never substitutes scheduled timestamps for actuals.

When the optional `schedule_relationship` column marks a trip `Canceled`
or `Cancelled`, that day still counts toward mapped coverage. Neither the
trip nor its visits supply runtime samples. A `Skipped` or canceled stop
visit invalidates only intervals that use that visit as an endpoint.
Other valid intervals and the independent whole-trip runtime remain usable.

Replay requires every referenced historical interval in the same trip on
the same day, across all alternatives for that slot. It never combines
partial days. When a slot has no complete profiles, the script still writes
usable statistics and costs. It leaves the affected OTP values blank through
linked returns and withholds incomplete period averages. Other vehicle
chains retain their estimates.

### Coverage denominator

By default, `days` counts distinct service dates with a mapped TIDES record
for that slot, including a duplicate day once. Dates with no TIDES row
are invisible to this measure. The date ranges in sources.csv do not tell
us which days actually had scheduled service.

For coverage against scheduled trips, pass `--expected-days dates.csv` (or
set `EXPECTED_DAYS`). Supply one `slot,service_date` row per expected
slot-day using the active GTFS calendar and exceptions, including dates
with no observations. Use the same analysis windows as
sources.csv. The file must cover every slot and every mapped day. Duplicate
and out-of-window entries are rejected. This changes coverage only.

Rates are fractions. Blank rates indicate no denominator or an assumed leg.
The default `--min-coverage 0.8` flags low coverage for review without
discarding observations or changing OTP. It is independent of the on-time
threshold. Missing data do not establish missed service, an AVL outage, or
a successful trip. Low coverage can bias the observed runtime distribution.
