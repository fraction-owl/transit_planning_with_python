# Policy and planning documents (placeholder)

This folder holds no documents. It is a prompt to create a `policy_and_planning_docs` folder in [your own data folder](../README.md#your-own-data-folder) and gather your agency's adopted policies and plans in it.

No script reads these documents. They are where you look up the values to enter in the settings files, and what you check results against. The numbers in `planning_settings_example/` are examples, not recommendations.

## What to gather

| Document | Use it to set or check | Settings file |
|---|---|---|
| Service standards or service guidelines | On-time target, load factor limits, stop spacing, coverage distance, minimum daily trips | `service_standards.txt` |
| Labor agreement or scheduling rules | Minimum layover and recovery time | `service_standards.txt` |
| Title VI program | Low-income cutoff, service area | `agency_settings.txt` |
| Bus stop design guidelines | Boardings that warrant a shelter, seating or a waste container | `stop_improvement_standards.txt` |
| Holiday service calendar | Dates to treat as holidays | `holidays.txt` |
| Transit development plan, strategic plan or network study | Planned changes to compare with results | None |

`python run_planning_tools.py --init` writes editable copies of the settings files to `planning_settings/`. Some settings start commented out: remove the `# ` to use one.

For each value you enter, consider adding a `#` comment line above it with the document, page and adoption date, so the next person can trace it. If your agency has not adopted a standard, note that too.
