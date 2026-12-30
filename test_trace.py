import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
from pathlib import Path
from unittest.mock import patch

import sqlite_fk_trace as trace


def cli(*args):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = trace.main(list(map(str, args)))
    return code, out.getvalue(), err.getvalue()


class ForeignKeyTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=OFF")

    def group(self, **options):
        result = trace.diagnose(self.db, **options)
        self.assertTrue(result["complete"], result["errors"])
        self.assertEqual(len(result["groups"]), 1)
        return result["groups"][0]

    def test_without_rowid_resolves_null_rowids(self):
        self.db.executescript(trace._DEMO)
        self.assertEqual(
            self.db.execute("PRAGMA foreign_key_check").fetchall(), [("job", None, "plan", 0)] * 2
        )
        group = self.group(sample=3, include_sql=True)
        self.assertEqual(group["verified_against_pragma"], "count")
        self.assertEqual(group["locator_columns"], ["team", "seq"])
        self.assertEqual(group["parent_columns"], ["code", "zone"])
        self.assertEqual(
            group["examples"],
            [
                {"locator": ["alpha", 2], "child_key": ["PRO", "NZ"]},
                {"locator": ["gamma", 4], "child_key": ["mini", "EU"]},
            ],
        )
        self.assertEqual(
            self.db.execute(group["sql"]).fetchall(),
            [("alpha", 2, "PRO", "NZ"), ("gamma", 4, "mini", "EU")],
        )

    def test_default_never_prints_actual_keys(self):
        self.db.executescript(trace._DEMO)
        output = trace.diagnose(self.db, include_sql=True)
        for key in ("alpha", "mini", "gamma"):
            self.assertNotIn(key, json.dumps(output))

    def test_existing_transaction_still_has_pending_writes(self):
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE p(id INTEGER PRIMARY KEY);
            CREATE TABLE c(ref INTEGER REFERENCES p DEFERRABLE INITIALLY DEFERRED);
            BEGIN;
            INSERT INTO c VALUES(30);
        """)
        before = self.db.total_changes
        self.assertEqual(self.group(sample=1)["examples"][0]["locator"], [1])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.db.execute("INSERT INTO p VALUES(30)")
        self.assertEqual(trace.diagnose(self.db)["violations"], 0)
        self.db.commit()
        self.assertEqual(self.db.execute("SELECT * FROM c").fetchall(), [(30,)])

    def test_inactive_connection_and_row_factory(self):
        self.db.executescript(trace._DEMO)
        self.db.row_factory = sqlite3.Row
        self.assertEqual(self.group()["count"], 2)
        self.assertFalse(self.db.in_transaction)
        self.assertIs(self.db.row_factory, sqlite3.Row)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 0)

    def test_missing_parent_ignores_null_children(self):
        self.db.executescript("""
            CREATE TABLE c(a,b,FOREIGN KEY(a,b) REFERENCES absent);
            INSERT INTO c VALUES(NULL, 3),(1, NULL),(1, 3);
        """)
        group = self.group(sample=2)
        self.assertTrue(group["missing_parent_table"])
        self.assertEqual(group["count"], 1)
        self.assertEqual(group["examples"][0]["locator"], [3])

    def test_explicit_target_order_is_preserved(self):
        self.db.executescript("""
            CREATE TABLE p(a, b, PRIMARY KEY (a,b));
            CREATE TABLE c(x,y,FOREIGN KEY(x,y) REFERENCES p(b,a));
            INSERT INTO p VALUES(1,2);
            INSERT INTO c VALUES(2,1),(1,2);
        """)
        group = self.group(sample=1)
        self.assertEqual(group["parent_columns"], ["b", "a"])
        self.assertEqual(group["examples"][0]["locator"], [2])

    def test_two_constraints_fail_on_same_row(self):
        self.db.executescript("""
            CREATE TABLE p(id PRIMARY KEY);
            CREATE TABLE c(x REFERENCES p, y REFERENCES p);
            INSERT INTO c VALUES(1,2);
        """)
        result = trace.diagnose(self.db)
        self.assertEqual(result["violations"], 2)
        self.assertEqual([g["constraint"] for g in result["groups"]], [0, 1])
        self.assertEqual({g["child_columns"][0] for g in result["groups"]}, {"x", "y"})

    def test_temp_tables_do_not_mask_main(self):
        self.db.executescript(
            trace._DEMO
            + """
            CREATE TEMP TABLE job(dummy);
            CREATE TEMP TABLE plan(code, zone);
            INSERT INTO temp.plan VALUES ('mini','EU');
        """
        )
        self.assertEqual(self.group(table="JOB")["count"], 2)

    def test_reserved_words_quotes_and_unusual_names(self):
        self.db.executescript("""
            CREATE TABLE "from"("x,y" TEXT PRIMARY KEY);
            CREATE TABLE "a""b"("it
ORDER BY 😀" TEXT REFERENCES "from"("x,y"));
            INSERT INTO "a""b" VALUES('oops');
        """)
        group = self.group(sample=1, include_sql=True)
        self.assertEqual(self.db.execute(group["sql"]).fetchall(), [(1, "oops")])

    def test_self_reference_and_implicit_key(self):
        self.db.executescript("""
            CREATE TABLE node(id TEXT PRIMARY KEY, parent TEXT REFERENCES NODE) WITHOUT ROWID;
            INSERT INTO node VALUES('A', NULL),('B','A'),('C','missing');
        """)
        self.assertEqual(
            self.group(sample=4)["examples"], [{"locator": ["C"], "child_key": ["missing"]}]
        )

    def test_shadowed_rowid(self):
        self.db.executescript("""
            CREATE TABLE p(id PRIMARY KEY);
            CREATE TABLE c(rowid, _ROWID_, ref REFERENCES p);
            INSERT INTO c VALUES(77,88,9);
        """)
        group = self.group(sample=1)
        self.assertEqual(group["locator_columns"], ["oid"])
        self.assertEqual(group["examples"][0]["locator"], [1])

    def test_no_safe_rowid_available(self):
        self.db.executescript("""
            CREATE TABLE c(oid, rowid, _rowid_, ref REFERENCES p);
            INSERT INTO c VALUES(1, 2, 3, 4);
        """)
        result = trace.diagnose(self.db, sample=1)
        self.assertFalse(result["complete"])
        self.assertIn("shadowed", result["errors"][0]["error"])
        self.assertFalse(result["groups"])

    def test_invalid_schema_is_incomplete_but_other_tables_are_checked(self):
        self.db.executescript(
            trace._DEMO
            + """
            CREATE TABLE bad(a REFERENCES plan(code));
            INSERT INTO bad VALUES('example');
        """
        )
        report = trace.diagnose(self.db, sample=1)
        self.assertFalse(report["complete"])
        self.assertEqual(report["violations"], 2)
        self.assertIn("schema mismatch", report["errors"][0]["error"])
        self.assertEqual(report["groups"][0]["child"], "job")
        self.assertEqual(self.group(table="job")["count"], 2)

    def test_mismatch_with_engine_withholds_samples(self):
        self.db.executescript(trace._DEMO)
        with patch.object(trace, "_query", return_value=("SELECT 4;", "SELECT 0")):
            result = trace.diagnose(self.db, sample=3, include_sql=True)
            self.assertFalse(result["complete"])
            self.assertEqual(result["groups"], [])
            self.assertEqual(result["violations"], 2)

    def test_wrong_rowid_even_with_same_count_is_refused(self):
        self.db.executescript("CREATE TABLE c(a REFERENCES absent); INSERT INTO c VALUES (1);")
        with patch.object(trace, "_query", return_value=("SELECT 4;", "SELECT 2")):
            report = trace.diagnose(self.db)
            self.assertFalse(report["complete"])
            self.assertFalse(report["groups"])

    def test_numeric_child_and_text_parent(self):
        self.db.executescript("""
            CREATE TABLE p(x TEXT PRIMARY KEY);
            INSERT INTO p VALUES('01');
            CREATE TABLE c(x INTEGER REFERENCES p);
            INSERT INTO c VALUES(1);
        """)
        self.assertEqual(self.db.execute("SELECT count(*) FROM p JOIN c ON p.x=c.x").fetchone(), (1,))
        self.assertEqual(self.group()["count"], 1)

    def test_affinity_collation_matrix(self):
        # Compare both table layouts with the independent rowid identities
        # reported by SQLite for identical rows in an ordinary table.
        types = ["TEXT", "INTEGER", "BLOB", "REAL", "NUMERIC"]
        values = [
            None,
            "a",
            "A",
            "a ",
            0,
            1,
            1.0,
            "01",
            "1.0",
            "1e0",
            "1",
            "0",
            "+1",
            " 1 ",
            b"1",
            b"",
            b"\xff",
            "",
            10,
            "10",
            3.125,
            "3.125",
        ]
        for parent, child, collation in product(types, types, ["BINARY", "NOCASE", "RTRIM"]):
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute(f"CREATE TABLE p(k {parent} COLLATE {collation} NOT NULL UNIQUE)")
                db.executemany("INSERT INTO p VALUES(?)", [("a",), ("01",), (3.125,)])
                for name, suffix in [("row_key", ""), ("no_row_key", "WITHOUT ROWID")]:
                    db.execute(
                        f"CREATE TABLE {name}(n INTEGER PRIMARY KEY, x {child} REFERENCES p(k)) {suffix}"
                    )
                    db.executemany(f"INSERT INTO {name} VALUES(?,?)", enumerate(values, 1))
                expected = sorted(r[1] for r in db.execute("PRAGMA foreign_key_check(row_key)"))
                result = trace.diagnose(db, sample=100)
                self.assertTrue(result["complete"], (parent, child, collation, result))
                self.assertEqual(result["violations"], 2 * len(expected))
                for group in result["groups"]:
                    self.assertEqual([r["locator"][0] for r in group["examples"]], expected)

    def test_blob_and_large_keys_json(self):
        self.db.executescript("""
            CREATE TABLE c(id BLOB PRIMARY KEY, k REFERENCES absent) WITHOUT ROWID;
            INSERT INTO c VALUES(x'ff00', 9223372036854775807);
        """)
        group = self.group(sample=1)
        self.assertEqual(
            group["examples"], [{"locator": [{"hex": "ff00"}], "child_key": [9223372036854775807]}]
        )
        json.dumps(group, allow_nan=False)

    def test_table_filter_and_bad_samples(self):
        self.db.executescript(trace._DEMO)
        for opts in (
            {"table": "other"},
            {"table": "job; SELECT 'hello'"},
            {"sample": -1},
            {"sample": 101},
            {"sample": True},
        ):
            with self.assertRaises(trace.TraceError):
                trace.diagnose(self.db, **opts)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(trace.diagnose(self.db, table="plan")["violations"], 0)

    def test_missing_file_not_created(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "missing.db"
            self.assertEqual(cli(path)[0], 2)
            self.assertFalse(path.exists())

    def test_cli_file_unchanged_and_sample_limited(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "space # غ % database.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.executescript(trace._DEMO)
            before = path.read_bytes()
            status, out, err = cli(path, "--json", "--values", 1)
            self.assertEqual(err, "")
            self.assertEqual(status, 1)
            self.assertEqual(len(json.loads(out)["groups"][0]["examples"]), 1)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(cli(path, "--table", "plan")[0], 0)

    def test_cli_demo_and_error_status(self):
        code, out, _ = cli("--demo")
        self.assertEqual(code, 1)
        self.assertNotIn("alpha", out)
        self.assertIn("primary-key", out)
        self.assertEqual(cli("--demo", "--values", 101)[0], 2)

    def test_cli_incomplete(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "bad.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("CREATE TABLE p(x); CREATE TABLE c(a REFERENCES p(x));")
            status, out, _ = cli(path, "--json")
            self.assertEqual(status, 2)
            self.assertFalse(json.loads(out)["complete"])

    def test_parent_integer_rowid_with_text_child(self):
        self.db.executescript("""
            CREATE TABLE p(id INTEGER PRIMARY KEY);
            CREATE TABLE c(ref TEXT REFERENCES p);
            INSERT INTO p VALUES(1);
            INSERT INTO c VALUES('01'),('1.0'),('not-a-number'),('1.5');
        """)
        group = self.group(sample=10)
        self.assertEqual(group["verified_against_pragma"], "rowids")
        self.assertEqual([r["locator"] for r in group["examples"]], [[3], [4]])

    def test_missing_collation_is_incomplete(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "custom.db"
            with closing(sqlite3.connect(path)) as db:
                db.create_collation("my_order", lambda a, b: (a > b) - (a < b))
                db.executescript("""
                    PRAGMA foreign_keys=OFF;
                    CREATE TABLE p(k TEXT PRIMARY KEY COLLATE my_order);
                    CREATE TABLE c(x REFERENCES p);
                    INSERT INTO c VALUES('EXAMPLE');
                """)
            code, out, err = cli(path, "--json")
            self.assertEqual(code, 2)
            self.assertNotIn("EXAMPLE", out + err)

    def test_wal_reader_sees_one_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "journal.db"
            with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path)) as reader:
                writer.execute("PRAGMA journal_mode=wal")
                writer.executescript("PRAGMA foreign_keys=OFF;" + trace._DEMO)
                reader.execute("BEGIN")
                self.assertEqual(trace.diagnose(reader)["violations"], 2)
                writer.execute("INSERT INTO plan VALUES ('PRO','NZ')")
                writer.commit()
                self.assertEqual(trace.diagnose(reader)["violations"], 2)
                reader.rollback()
                self.assertEqual(trace.diagnose(reader)["violations"], 1)
                self.assertEqual(json.loads(cli(path, "--json")[1])["violations"], 1)


if __name__ == "__main__":
    unittest.main()
