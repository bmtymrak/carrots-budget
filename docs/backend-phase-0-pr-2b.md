# PR 2B — savings activity, validation and reports

Built on PR 2A commit `ba2d30e`, on `codex/backend-phase-0-pr-2b`.
Changes remain staged and uncommitted. No changes to the repository database
are part of implementation or verification.

## One set of rules

Every account uses explicit ordinary expenses, contributions to savings, and
purchases from savings. There is no activation flag, finance state table,
revision counter, or legacy reporting mode. The old checkbox remains stored for
historical context; it does not determine intent or appear in entry forms.

Ordinary entry needs no extra selection. Savings entry requires an explicit
kind, positive amount, category and date. Receipt lines retain individual kinds;
recurring definitions copy their kind into dated purchases, where the effective
month/category is checked. Savings purchases may overdraw a fund.

Every categorized purchase or income requires exactly one owned budget item in
its calendar month; zero allocations are valid. Category type is consistent
within an owner/category/year. Before activity, a type edit changes peer months
together, preserving amounts and notes. Any purchase or income, including zero
income, locks the type. Budget/category/period deletion and reassignment cannot
orphan transactions. Unchanged-type amount/note edits remain allowed.

| Value | Meaning |
| --- | --- |
| Spent | Ordinary spending E, including uncategorized expenses |
| Total spent | E + savings purchases W |
| Contributions | C |
| Added to savings | C + extra savings income I |
| Contribution remaining | Plan B − C; negative variance displays as above plan |
| Contribution progress | C / B; zero plan displays “No plan” |
| Combined plan usage | (E + C) / total plan |
| Budgeted income minus spending and contributions | Uncategorized income − (E + C) |
| Full-year savings fund | Incoming rollover + C + I − W |
| Full-year spending remaining | Spending plan − E + categorized spending income |
| Full-year spending fund | Incoming rollover + spending remaining |

Monthly/YTD exclude rollover and show no accumulated fund balance. Full-year
rows and totals show fund balances separately, including shortfalls. Percentage
text can exceed 100%; bar width is capped. “Spent + saved” retains E + C + I.
The template-unused `total_income_spent_diff` retains all income minus (E+C+I).
Linked refunds and carry-forward corrections remain PR 2C.

## One-time production review

For your single-account production setup, review happens during a maintenance
window. Rehearse on a database copy first. Back up production and stop **all**
application writers before starting; do not serve requests at the intermediate
migration checkpoint. There is no runtime compatibility mode.

For an empty database, normal `migrate` completes both migrations without review.
For retained history:

```sh
# Select the protected copy first when rehearsing.
export CARROTS_DB_PATH=/path/to/review-copy.sqlite3
.venv/bin/python manage.py migrate purchases 0011

# Export existing purchases and recurring definitions with no guessed kinds.
.venv/bin/python scripts/review_finance_activity.py --export /private/review.json
```

Migration 0011 adds nullable activity fields and row-level checks, preserving
old values. The export is created even if the audit then reports unresolved
records and exits nonzero. Set each exported `activity_kind` to `expense`,
`contribution`, or `savings_purchase` after reviewing the included context.
The script covers the whole database, without per-user activation options.

You may instead classify records manually in this stopped database. Neither
method should infer intent from the old checkbox or amount sign. Missing monthly
budgets, mixed category types, wrong owners and invalid plans need deliberate
repairs too; this script changes only the activity kind.

```sh
# Trial mapping: validate everything, then roll back.
.venv/bin/python scripts/review_finance_activity.py --mapping /private/review.json

# Apply reviewed classifications with a private before/after recovery log.
.venv/bin/python scripts/review_finance_activity.py --mapping /private/review.json --apply --audit-log /private/applied.json

# Re-audit and finish the cutover before restarting the application.
.venv/bin/python scripts/review_finance_activity.py
.venv/bin/python manage.py migrate
```

A stale fingerprint, invalid kind, constraint failure or failed audit rolls back
the entire mapping. Fingerprints include notes and ownership, not only amounts.
Review/log files use mode 0600 and existing files are never overwritten. The log
is written before commit; a commit failure can leave an attempted-change log,
so compare its after-fingerprints with the database before assuming success.

Migration 0012 independently validates all retained data using historical models,
then makes both activity fields non-null with no default. It refuses unresolved
intent, bad ownership, missing/duplicate monthly matches, mixed types, invalid
plans and inconsistent periods. It does not silently delete or classify history.
The review script refuses to edit a database after this final migration.

These are new, uncommitted migrations replacing the earlier PR 2B draft. If an
isolated demo database used that draft migration, create a new demo database;
do not fake migration history or reuse that database as production.

## Writes and recovery

`finance_write` starts a transaction with a no-op UPDATE of the existing user's
primary key. This acquires a real write lock **before** validation reads without
changing the user's data. Nested calls reuse the boundary. On SQLite, writes
serialize at database scope; no separate state row or counter is needed.

Finance HTTP mutations enter this boundary before the view reads its inputs.
Model/service writes and queryset deletion use the same ordering. One internal
peer-type update is allowed after checking the whole year's transaction history.
Ordinary bulk updates/imports are rejected because they bypass individual saves.
Finance admin editing remains read-only; use application workflows or validated
model saves. Raw SQL, fixture loading and base-class bypasses are maintenance
operations, not supported live finance writers. Database constraints do not
replace cross-table application validation.

Busy/locked failures roll back and return HTTP 503 with a retry message. HTMX
shows the message but does not resubmit. Validation failures show a modal with
no partial writes; close and reopen the form to correct the submission.

`FINANCE_WRITES_PAUSED=true` can pause guarded finance writes while leaving
reports available. After typed data exists, retain the schema and use a
compatible fix or a rehearsed backup restore. Migration 0011 refuses reversal
once any kind is stored; reverting to category-only reporting loses meaning.

## Isolated demonstration and verification

```sh
export CARROTS_DB_PATH=/tmp/carrots-pr2b-universal-demo.sqlite3
.venv/bin/python manage.py migrate --settings=project.test_settings
.venv/bin/python manage.py seed_finance_demo --username finance-demo --password local-demo-only --settings=project.test_settings
.venv/bin/python manage.py runserver 127.0.0.1:8766 --settings=project.test_settings --noreload
```

The seed command creates a new account and refuses an existing username. Log in
as `finance-demo@example.test` with the supplied password. Without a password,
login is disabled. January/full-year 2026 includes a $480 Home repair fund with
15% progress, an above-plan example at 125%, and a −$200 shortfall. No activation
command is required.

```sh
.venv/bin/python manage.py test --settings=project.finance_test_settings --noinput
.venv/bin/python manage.py makemigrations --check --dry-run --settings=project.test_settings
FINANCE_DEMO_URL=http://127.0.0.1:8766 npm run test:browser -- --workers=1
```

The file-backed settings exercise real separate-connection SQLite contention;
in-memory settings skip those five tests. The two live browser checks require
the demo URL. Migration tests exercise unresolved history, reviewed mappings,
dry-run rollback, stale-review rejection, missing matches, clean installation,
required kinds and refusal to lose typed history. Ordinary test fixtures now
supply explicit kinds and supporting budgets instead of depending on a disabled
validation mode.

Verified on 21 September 2026: **234 backend tests passed**, including all five
file-backed concurrency cases. After removing the remaining legacy form markup,
**53 focused form/write/service tests** and **6 browser checks** passed. Django
system checks, migration consistency and diff whitespace checks also passed.
All browser/demo work used a new database under `/tmp`.
