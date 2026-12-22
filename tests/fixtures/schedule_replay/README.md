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
the two usable days. Its return has a five-minute gap and needs all five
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
Match visits by service_date and trip_id_performed. Check scheduled trip IDs
against the active GTFS release before mapping them to planning slots.

In sources.csv, a slot identifies a comparable scheduled trip. Map its route
and scheduled ID for each inclusive service-date range. Use additional rows
for changes of signup and disjoint seasonal windows. Source sequences must
mean the same thing across the selected dates. Separate the runs if they
change. A performed trip can map to only one slot.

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
- **By trip** shows the next slot, full scheduled gap and modeled running
  percentiles, including adjusted and assumed legs. It excludes initial
  delay and holds from running percentiles. Each terminal has equal weight.
- **By segment** shows historical percentiles before adjustments on complete
  profiles. New legs have zero observations. Changes compare unique matching
  endpoint pairs within the same slot. Unmatched or repeated pairs stay blank.
- **Coverage** counts duplicate slot-days and incomplete observations.
  Missing events, duplicate sequences and nonpositive intervals cannot supply
  a profile. All options use common complete days per slot. Day sets may
  differ between slots. A slot without usable history stops the run.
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
