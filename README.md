<h1 style="text-align:center;"><img src="static/images/carrots_logo.svg" alt="Carrots Logo" width="50" style="vertical-align: middle;"/> <span style="vertical-align: middle;">Carrots Budgeting</span></h1>

<h2 style="text-align: center; border-bottom: none;">A personal finance web app for budgeting and spending tracking built with Django</h2>

Designed to replace a spreadsheet-based budgeting system, Carrots Budgeting streamlines the budgeting and spending tracking process to provide an up-to-date financial picture with the flexibility to match different budgeting strategies.

## Features
- Create your budgets your way. Spending is lumpy - you can spread out your budgeting across the whole year or tailor each month's budget to be as accurate as you need.
- No matter how you budget, the yearly summary tracks progress throughout the year so you'll know if you are on track to meeting your goals.
- Track how much is spent, progress towards savings goals, and income earned.
- Ability to assign income to specific budgeting categories.
- Create funds that rollover from year to year.


## Technologies
- Django/Python backend
- Frontend with Django templates using HTMX and vanilla Javascript for interactivity
- Authentication using django-allauth

## Upgrading an existing SQLite database

If you have historical purchases at migration 0010, start with the
[SQLite backup review and migration guide](docs/finance-sqlite-rollout.md)
before running `manage.py migrate`. The offline tool reviews a standalone backup
and builds a separate verified database for deployment.

## Testing

Run the full test suite with the dedicated test settings:

```bash
uv run manage.py test --settings=project.test_settings --noinput --timing
```

Run selected test modules with the same settings:

```bash
uv run manage.py test budgets.tests.test_services purchases.tests.test_services --settings=project.test_settings --noinput --timing
```

The small browser interaction suite uses Playwright with an installed Chrome browser:

```bash
npm ci
npm run test:browser
```
