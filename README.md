# SQLite FK Trace · SQLite foreign key diagnostics

**Which rows broke the foreign key?** SQLite reports a null row ID for every violation in a `WITHOUT ROWID` table. Trace the failing constraint to the child’s primary key, see the missing reference and get a reusable diagnostic query.

[**Try the browser example ↗**](https://abdallah-mosulhy.github.io/kitfold-html/examples.html#sqlite-fk-trace) · [Downloads](https://github.com/abdallah-mosulhy/sqlite-fk-trace/releases/latest) · No sign-in

[Download the Python wheel](https://github.com/abdallah-mosulhy/sqlite-fk-trace/releases/latest/download/sqlite_fk_trace-1.0.0-py3-none-any.whl) · [Single file](sqlite_fk_trace.py) · [العربية](README_AR.md) · [MIT](LICENSE)

[![Parent ID 42 → Trace child reference → Parent missing](walkthrough.gif)](https://abdallah-mosulhy.github.io/kitfold-html/examples.html#sqlite-fk-trace)

## See it in one command

```sh
python sqlite_fk_trace.py --demo --values 2
```

The built-in example uses an in-memory database. The two broken rows look identical in the [standard check](https://www.sqlite.org/pragma.html#pragma_foreign_key_check).

| PRAGMA foreign_key_check | Child primary key | Missing parent key |
| --- | --- | --- |
| `job · NULL · plan · 0` | `["alpha", 2]` | `["PRO", "NZ"]` |
| `job · NULL · plan · 0` | `["gamma", 4]` | `["mini", "EU"]` |

A third row refers to `pro` in lowercase and matches the parent’s `NOCASE` column. Another has a null component and requires no matching parent. Run with `--sql` to see the exact SELECT. The demo exits **1** because it found two violations.

## Inspect a database

Use Python 3.10+ with SQLite 3.37+ and a trusted local database. The script uses only the standard library. Install the downloaded wheel with `python -m pip install sqlite_fk_trace-1.0.0-py3-none-any.whl` to get the command below, or run `python sqlite_fk_trace.py` directly.

```sh
sqlite-fk-trace app.sqlite
sqlite-fk-trace app.sqlite --table job --sql
sqlite-fk-trace app.sqlite --table job --values 3 --json
```

- Default output includes schema names and counts. **Row values are opt-in.** `--values N` shows up to 100 locator and foreign key pairs per failing constraint. A BLOB is shown as a hex object. Treat reports with examples as private data.
- `--table` selects a **child** table. `--sql` adds a quoted SELECT for each verified group. Running that query separately returns all matches and can expose real values. `--json` includes checks, counts, groups and errors.
- **Exit 0** means no stored violations found in scope. **1** means violations. **2** means incomplete verification or an input error. Check `complete` before reading the total. A child failing two constraints counts twice.

The CLI opens an existing database with [mode=ro](https://sqlite.org/uri.html#coreqp) and enables query-only mode on its own connection. It does not repair data, change the schema or enable foreign key enforcement. Normal SQLite locking and [WAL sidecar behavior](https://www.sqlite.org/wal.html#read_only_databases) still apply. A reader may need access to the WAL and shared-memory files.

## Catch a deferred violation before commit

A separate CLI process cannot see your pending changes. Pass the existing Python connection to inspect a transaction while your application still owns it.

```python
import sqlite3
from contextlib import closing
from sqlite_fk_trace import diagnose

with closing(sqlite3.connect(":memory:")) as db:
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE item(id INTEGER PRIMARY KEY);
        CREATE TABLE line(item_id INTEGER REFERENCES item
            DEFERRABLE INITIALLY DEFERRED);
        BEGIN;
        INSERT INTO line VALUES(7);
    """)
    report = diagnose(db, sample=1, include_sql=True)
    assert report["complete"] and report["violations"] == 1
    print(report["groups"][0]["examples"])
    assert db.in_transaction
    db.rollback()
```

If an immediate write already failed, the rejected row may never have been stored. This tool cannot reconstruct that write. It can inspect stored violations and deferred changes visible on the connection. It preserves the caller’s transaction, row factory and enforcement setting. Without an open transaction it starts and rolls back its own read snapshot. Use the default string text factory and ordinary SQLite value types.

## Why a simple join can mislead

Suppose a parent stores the text `'01'` and the child stores the integer `1`. Comparing the bare columns can match them numerically even though the reference fails. The generated predicate puts the parent on the left and uses unary plus on the child, such as `p.code = +c.ref`. This keeps the [parent collation and affinity](https://www.sqlite.org/foreignkeys.html#fk_basics) in charge by [removing the child expression’s affinity](https://www.sqlite.org/datatype3.html#affinity_of_expressions). Every child key component must be non-null.

1. Inspect ordinary tables in `main`. Match each violation to the ID in `foreign_key_list` and resolve implicit primary keys in declared order.
2. Cross-check the SELECT against SQLite in the same snapshot. For rowid tables, compare the **exact row ID set**. For `WITHOUT ROWID`, SQLite exposes only a **count** for each constraint. The key identities come from the SELECT. Matching counts alone cannot independently prove each identity.
3. If the check disagrees, withhold the query and examples for that group and mark the report incomplete. Schema mismatches, missing collations and shadowed row ID aliases can also prevent a complete diagnosis.

Virtual, shadow, temporary and attached tables are outside scope. The tool scans child tables and may scan a failing group again. Memory for ordinary tables grows with the number of broken row IDs. Prefer a table filter on large databases.

## Test

```sh
python -W error -m unittest
```

The suite covers composite references, 150 combinations of affinity, collation and table layout, quoted identifiers, WAL snapshots, ambiguous schema failures, deferred transactions and checks that input bytes stay unchanged.

## Related tools

- [CSV Witness](https://github.com/abdallah-mosulhy/duckdb-csv-witness) — See which records DuckDB skipped and which values changed.
- [Pairshift](https://github.com/abdallah-mosulhy/pairshift) — See which text IDs become accidental matches after type inference.
