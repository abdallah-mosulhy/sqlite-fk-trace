"""Explain SQLite foreign key violations, including keys in WITHOUT ROWID tables."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import string
import sys
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_DEMO = """
CREATE TABLE plan (
    code TEXT COLLATE NOCASE, zone TEXT, PRIMARY KEY (code, zone)
) WITHOUT ROWID;
CREATE TABLE job (
    team TEXT, seq INTEGER, plan_code TEXT, region TEXT,
    PRIMARY KEY (team, seq),
    FOREIGN KEY (plan_code, region) REFERENCES plan
) WITHOUT ROWID;
INSERT INTO plan VALUES ('PRO', 'EU');
INSERT INTO job VALUES
    ('alpha', 1, 'pro', 'EU'),
    ('alpha', 2, 'PRO', 'NZ'),
    ('beta', 3, 'trial', NULL),
    ('gamma', 4, 'mini', 'EU');
"""


class TraceError(Exception):
    """A diagnosis could not be completed reliably."""


def _key(value):
    # SQLite identifier comparisons fold ASCII, not arbitrary Unicode.
    return value.translate(_UPPER)


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _value(v):
    if isinstance(v, bytes):
        return {"hex": v.hex()}
    if isinstance(v, float) and not math.isfinite(v):
        return {"float": str(v)}
    return v


@contextmanager
def _snapshot(db):
    """Own a read transaction only when the caller has none."""
    with closing(db.cursor()) as cursor:
        cursor.row_factory = None
        owned = not db.in_transaction
        if owned:
            cursor.execute("BEGIN")
        try:
            yield cursor
        finally:
            if owned and db.in_transaction:
                cursor.execute("ROLLBACK")


def _columns(cur, table):
    return list(cur.execute(f"PRAGMA main.table_xinfo({_q(table)})"))


def _primary(columns):
    return [c[1] for c in sorted(columns, key=lambda c: c[5]) if c[5]]


def _locator(cur, child, without_rowid):
    columns = _columns(cur, child)
    if without_rowid:
        primary = _primary(columns)
        if not primary:
            raise TraceError("No primary key found for a WITHOUT ROWID table.")
        return primary
    names = {_key(c[1]) for c in columns}
    for alias in ("rowid", "_rowid_", "oid"):
        if _key(alias) not in names:
            return [alias]
    raise TraceError("All three SQLite rowid aliases are shadowed by declared columns.")


def _query(child, parent, present, locator, local, remote, without_rowid):
    def field(alias, name):
        return alias + "." + _q(name)

    columns = [field("c", name) for name in locator + local]
    clauses = [field("c", name) + " IS NOT NULL" for name in local]
    if present:
        # The parent decides the collation and affinity. Unary + strips the
        # child column's affinity without converting its stored value.
        tests = [f"{field('p', p)} = +{field('c', c)}" for c, p in zip(local, remote)]
        clauses.append(
            f"NOT EXISTS (\n    SELECT 1 FROM main.{_q(parent)} AS p\n"
            "    WHERE " + "\n      AND ".join(tests) + "\n  )"
        )
    order = ", ".join(field("c", col) for col in locator)
    body = f"\nFROM main.{_q(child)} AS c\nWHERE " + "\n  AND ".join(clauses)
    statement = "SELECT " + ", ".join(columns) + body + "\nORDER BY " + order + ";"
    verification = "SELECT " + ("count(*)" if without_rowid else columns[0]) + body
    return statement, verification


def _check_candidates(cur, sql, verify, expected, ids, locator_count, sample):
    # Fetch no user data into Python by default except for ordinary rowids
    # needed for the exact cross-check. Compare before exposing any examples.
    if ids is not None:
        remaining = set(ids)
        for (rid,) in cur.execute(verify):
            if rid not in remaining:
                raise TraceError("Candidate row IDs disagree with SQLite. Details withheld.")
            remaining.remove(rid)
        if remaining or len(ids) != expected:
            raise TraceError("Candidate row IDs disagree with SQLite. Details withheld.")
    else:
        count = cur.execute(verify).fetchone()[0]
        if count != expected:
            raise TraceError("Candidate count disagrees with SQLite. Details withheld.")
    if not sample:
        return []
    result = []
    for row in cur.execute(sql[:-1] + "\nLIMIT ?", (sample,)):
        result.append(
            {
                "locator": [_value(v) for v in row[:locator_count]],
                "child_key": [_value(v) for v in row[locator_count:]],
            }
        )
    return result


def _explain(cur, tables, child, without_rowid, spec, total, ids, sample, include_sql):
    spec = sorted(spec, key=lambda part: part[1])
    parent_name = spec[0][2]
    local = [part[3] for part in spec]
    remote = [part[4] for part in spec]
    parent_entry = tables.get(_key(parent_name))
    parent = parent_entry[0] if parent_entry else parent_name
    if parent_entry and parent_entry[1] != "table":
        raise TraceError("The target is not an ordinary table.")
    if parent_entry and all(col is None for col in remote):
        remote = _primary(_columns(cur, parent))
    if len(remote) != len(local) or (parent_entry and None in remote):
        raise TraceError("Parent key shape could not be resolved.")
    locator = _locator(cur, child, without_rowid)
    statement, verify = _query(child, parent, bool(parent_entry), locator, local, remote, without_rowid)
    examples = _check_candidates(cur, statement, verify, total, ids, len(locator), sample)
    group = {
        "child": child,
        "constraint": spec[0][0],
        "child_columns": local,
        "parent": parent,
        "parent_columns": remote,
        "missing_parent_table": not bool(parent_entry),
        "count": total,
        "locator_kind": "primary-key" if without_rowid else "rowid",
        "locator_columns": locator,
        "verified_against_pragma": "count" if without_rowid else "rowids",
    }
    if sample:
        group["examples"] = examples
    if include_sql:
        group["sql"] = statement
    return group


def _problem(error):
    if isinstance(error, TraceError):
        return str(error)
    if "foreign key mismatch" in str(error).lower():
        return "Foreign key schema mismatch. Check the target columns, uniqueness and collation."
    if "collation" in str(error).lower():
        return "A required collation is unavailable."
    return "SQLite could not inspect this table or decode its values."


def diagnose(
    db: sqlite3.Connection, *, table: str | None = None, sample: int = 0, include_sql: bool = False
) -> dict:
    """Inspect the main schema, including uncommitted changes on this connection.

    Existing transactions, row factories and foreign key settings are left alone.
    Pass sample=1..100 to include real locator and child key values per group.
    """
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise TraceError("SQLite 3.37+ is required for PRAGMA table_list.")
    if db.text_factory is not str:
        raise TraceError("Use a connection with the default str text_factory.")
    if table is not None and not isinstance(table, str):
        raise TraceError("Expected a child table name.")
    if type(sample) is not int or not 0 <= sample <= 100:
        raise TraceError("Sample size must be an integer from 0 through 100.")
    groups, errors = [], []
    total = 0
    checked = 0
    with _snapshot(db) as cur:
        if cur.execute("PRAGMA foreign_keys").fetchone() is None:
            raise TraceError("This SQLite build lacks foreign key enforcement support.")
        tables = {
            _key(row[1]): (row[1], row[2], bool(row[4])) for row in cur.execute("PRAGMA main.table_list")
        }
        if not tables:
            raise TraceError("SQLite table list is unavailable.")
        ordinary = sorted(
            (name, wr)
            for name, kind, wr in tables.values()
            if kind == "table" and not _key(name).startswith("SQLITE_")
        )
        if table is not None:
            ordinary = [(n, wr) for n, wr in ordinary if _key(n) == _key(table)]
            if not ordinary:
                raise TraceError("No matching ordinary child table in main.")
        for name, wr in ordinary:
            try:
                specs = defaultdict(list)
                for spec in cur.execute(f"PRAGMA main.foreign_key_list({_q(name)})"):
                    specs[spec[0]].append(spec)
                if not specs:
                    continue
                counts = defaultdict(int)
                reported = defaultdict(set)
                for _, rid, _, fk in cur.execute(f"PRAGMA main.foreign_key_check({_q(name)})"):
                    counts[fk] += 1
                    if not wr:
                        reported[fk].add(rid)
                checked += len(specs)
            except (sqlite3.Error, UnicodeError) as exc:
                errors.append({"child": name, "error": _problem(exc)})
                continue
            for fk, count in sorted(counts.items()):
                total += count
                try:
                    if fk not in specs:
                        raise TraceError("SQLite returned an unknown constraint index.")
                    groups.append(
                        _explain(
                            cur,
                            tables,
                            name,
                            wr,
                            specs[fk],
                            count,
                            None if wr else reported[fk],
                            sample,
                            include_sql,
                        )
                    )
                except (sqlite3.Error, UnicodeError, TraceError) as exc:
                    errors.append(
                        {"child": name, "constraint": fk, "count": count, "error": _problem(exc)}
                    )
    return {
        "sqlite": sqlite3.sqlite_version,
        "checked_constraints": checked,
        "violations": total,
        "complete": not errors,
        "groups": groups,
        "errors": errors,
    }


def _printable(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def _summary(report):
    label = "checked" if report["complete"] else "INCOMPLETE"
    lines = [
        f"{report['violations']} violations | {report['checked_constraints']} constraints | {label}"
    ]
    for group in report["groups"]:
        lines.append(
            f"{_printable(group['child'])} FK #{group['constraint']} "
            f"{_printable(group['child_columns'])} -> {_printable(group['parent'])} "
            f"{_printable(group['parent_columns'])} | {group['count']} rows"
        )
        if group["missing_parent_table"]:
            lines.append("  Parent table is missing.")
        lines.append(f"  {group['locator_kind']} {_printable(group['locator_columns'])}")
        for row in group.get("examples", []):
            lines.append(f"    {_printable(row['locator'])} -> {_printable(row['child_key'])}")
        if "sql" in group:
            lines.append(group["sql"])
    for error in report["errors"]:
        lines.append("  " + _printable(error))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("database", nargs="?", type=Path, help="trusted local SQLite file")
    source.add_argument("--demo", action="store_true", help="use an in-memory synthetic database")
    parser.add_argument("--table", help="restrict to a child table")
    parser.add_argument(
        "--values", type=int, default=0, metavar="N", help="show up to N rows per constraint (0-100)"
    )
    parser.add_argument("--sql", action="store_true", help="include diagnostic SELECT statements")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)
    try:
        if args.demo:
            connection = sqlite3.connect(":memory:")
        else:
            uri = args.database.resolve(strict=True).as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=3)
        with closing(connection) as db:
            if args.demo:
                db.executescript("PRAGMA foreign_keys=OFF;\n" + _DEMO)
            db.execute("PRAGMA query_only=ON")
            report = diagnose(db, table=args.table, sample=args.values, include_sql=args.sql)
    except TraceError as exc:
        print(f"sqlite-fk-trace: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, UnicodeError, ValueError, RuntimeError):
        print("sqlite-fk-trace: could not open or inspect the database", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False) if args.json else _summary(report))
    if not report["complete"]:
        return 2
    return int(bool(report["violations"]))


if __name__ == "__main__":
    raise SystemExit(main())
