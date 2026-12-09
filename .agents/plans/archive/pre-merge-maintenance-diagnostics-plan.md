# Pre-merge maintenance and browser diagnostics

- Start the real chat database compaction endpoint and pause SQLite at `VACUUM`. Attempt to queue text-only work during compaction. Red admits the task before SQLite completes. Green delays admission, allows status reads, and releases admission even if the request waiting on compaction is cancelled.
- At the Playwright launch boundary, report a synthetic Chromium exit containing a signal and private launch details. Run the application browser tool and inspect the returned failure and emitted event. Red exposes the native diagnostics. Green retains bounded phase, error type, and exit signal while omitting the launch command and stderr.
- Admit the changed scenarios in the validation inventory, run them red then green, and verify adjacent browser and image maintenance scenarios and the production Python checks. Record reports here and archive the completed plan.
- Add the approved architecture text for browser and image ownership. Present the ADR text for approval before writing the new records.

## Evidence

- The initial scenarios reproduced early task admission and Chromium output in the failure event in `validation/runs/pytest_20261209_184046_28055ff9f0/report.md`.
- The final run passed 14 scenarios in `validation/runs/pytest_20261209_184302_50ebb533c2/report.md`. The compaction scenario also confirms that a duplicate request returns 409 and task status reads remain available. The Chromium scenario uses a synthetic Playwright launch error to check the application boundary without crashing the real browser.
- Ruff, Black, mypy, both routing guards, the validation inventory, and `git diff --check` passed.
