# Payday

A local budgeting app organised around paychecks. Plan transfers, check bill dates against a calendar, split savings goals across paydays and review the year.

## Run locally

Use Python 3.11 or newer. No package installation is required.

```sh
python3 server.py
```

Open http://127.0.0.1:8799. The first launch creates a local SQLite database with fictional examples. Choose **Bills → Settings** to adjust the payday schedule. Choose an emoji for a fully local logo. Entering a website domain for a logo requests its favicon from Google.

## Design

- Python's standard library serves the interface and JSON endpoints over loopback.
- SQLite holds recurring schedules, price changes, single-charge overrides and transfer history.
- The web interface uses plain JavaScript and CSS. The calendar and annual summary share the same bill occurrence calculations as each paycheck.

This is a single-user local app. Keep the server private and exclude databases and backups from Git. It does not connect to a bank or initiate payments.

Run the calculation tests with `python3 -m unittest`.
