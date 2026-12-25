"""Break a real database in five ways and see whether the drill notices.

    python3 lab.py                 all of them
    python3 lab.py missing_wal     one

Builds a throwaway PostgreSQL server and pgBackRest repository under /tmp, with
a client writing about 100 rows a second and remembering every commit the server
confirmed. After each disaster that list says exactly what was lost.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psycopg

from drill import drill, find_pg_bin, run

os.environ["PGUSER"] = "postgres"  # the lab may run as any user but root
BIN = find_pg_bin()
STANZA = "lab"
SCHEMA = """
CREATE SCHEMA drill;
CREATE TABLE drill.heartbeat (at timestamptz PRIMARY KEY);
CREATE TABLE orders (id bigint PRIMARY KEY, at timestamptz NOT NULL DEFAULT clock_timestamp(), note text);
"""


class Lab:
    """One primary, one repository, one busy client."""

    def __init__(self, archive_timeout=5):
        self.root = Path(tempfile.mkdtemp(prefix="lab-"))
        self.data, self.repo = self.root / "pg", self.root / "repo"
        conf = self.root / "pgbackrest.conf"
        conf.write_text(
            f"[global]\nrepo1-path={self.repo}\nlog-path={self.root}\nlock-path={self.root}/lock\n"
            f"spool-path={self.root}/spool\n"
            "log-level-console=warn\nstart-fast=y\nrepo1-retention-full=2\n"
            f"[{STANZA}]\npg1-path={self.data}\npg1-socket-path={self.root}\n"
        )
        self.pgbackrest = ["pgbackrest", f"--config={conf}", f"--stanza={STANZA}"]
        run(BIN / "initdb", "-D", self.data, "-A", "trust", "-U", "postgres", "--data-checksums")
        with (self.data / "postgresql.conf").open("a") as f:
            f.write(
                f"listen_addresses=''\nunix_socket_directories='{self.root}'\narchive_mode=on\n"
                f"archive_command='{' '.join(self.pgbackrest)} archive-push %p'\narchive_timeout={archive_timeout}\n"
            )
        run(BIN / "pg_ctl", "-D", self.data, "-l", self.root / "primary.log", "-w", "start")
        self.sql(SCHEMA)
        run(*self.pgbackrest, "stanza-create")
        self.acked = []  # (id, commit time) for every row the server confirmed
        self.stopping = threading.Event()
        self.client = threading.Thread(target=self._write, daemon=True)
        self.client.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stopping.set()
        self.client.join()
        subprocess.run([BIN / "pg_ctl", "-D", self.data, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(self.root, ignore_errors=True)

    def connect(self):
        return psycopg.connect(host=str(self.root), user="postgres", dbname="postgres", autocommit=True)

    def sql(self, statement):
        with self.connect() as c:
            c.execute(statement)

    def _write(self):
        n = 0
        try:
            with self.connect() as c:
                while not self.stopping.wait(0.01):
                    n += 1
                    at = c.execute(
                        "INSERT INTO orders (id, note) VALUES (%s, repeat('x', 200)) RETURNING extract(epoch FROM at)",
                        (n,),
                    ).fetchone()[0]
                    self.acked.append((n, float(at)))
                    if n % 100 == 0:
                        c.execute("INSERT INTO drill.heartbeat VALUES (clock_timestamp())")
        except psycopg.Error:
            pass  # the server died or the table went away, which is the point

    def backup(self):
        run(*self.pgbackrest, "--type=full", "backup")

    def kill(self):
        """Power cut, and the disk goes with it."""
        pid = int((self.data / "postmaster.pid").read_text().split()[0])
        subprocess.run(["pkill", "-9", "-P", str(pid)])
        subprocess.run(["kill", "-9", str(pid)])
        self.client.join()
        shutil.rmtree(self.data)

    def tools_that_pass(self):
        """Which of pgBackRest's own checks think this repository is fine."""
        passing = []
        for name in ("info", "check", "verify"):
            verbose = ["--output=text", "--verbose"] if name == "verify" else []
            done = subprocess.run([*self.pgbackrest, *verbose, name], capture_output=True, text=True)
            if done.returncode == 0 and "status: error" not in done.stdout:
                passing.append(name)
        return passing

    def drill(self, **kwargs):
        restored = {}

        def inspect(copy):
            restored["ids"] = {int(i) for i in copy.query("SELECT id FROM orders").split()}

        extra = [arg for arg in self.pgbackrest[1:] if not arg.startswith("--stanza")]
        result = drill(STANZA, BIN, extra=extra, inspect=inspect, timeout=120, workdir=self.root, **kwargs)
        return result, restored.get("ids")

    def lost(self, ids, until=None):
        """Confirmed commits that are not in the restored copy: how many, and spanning how long."""
        expected = [(n, at) for n, at in self.acked if until is None or at < until]
        missing = [at for n, at in expected if n not in ids]
        return len(missing), (expected[-1][1] - missing[0] if missing else 0.0)


# Each scenario returns what happened, and raises AssertionError if the drill got it wrong.


def healthy(archive_timeout=5):
    """Nothing is wrong. The drill must pass."""
    with Lab(archive_timeout) as lab:
        lab.backup()
        time.sleep(12)
        result, ids = lab.drill(max_age=30)
        assert result.ok, result.problems
        assert ids, "restored copy is empty"
        return result, None, "passes"


def dropped_table():
    """Someone drops a table in production. Go back to the moment before."""
    with Lab() as lab:
        lab.backup()
        time.sleep(5)
        before = lab.connect().execute("SELECT clock_timestamp()").fetchone()[0]
        time.sleep(0.5)
        lab.sql("DROP TABLE orders")
        lab.sql("SELECT pg_switch_wal()")
        time.sleep(3)
        result, ids = lab.drill(target=before.isoformat(sep=" "))
        assert result.ok, result.problems
        lost = lab.lost(ids, until=before.timestamp())
        assert lost[0] == 0, f"lost {lost[0]} rows committed before the target"
        return result, lost, "table recovered"


def lost_server(archive_timeout=5):
    """The server and its disk are gone. Only the archive is left."""
    with Lab(archive_timeout) as lab:
        lab.backup()
        time.sleep(archive_timeout * 1.8)
        lab.kill()
        result, ids = lab.drill(max_age=archive_timeout + 30)
        assert result.ok, result.problems
        lost = lab.lost(ids)
        assert lost[1] <= archive_timeout + 3, f"lost {lost[1]:.0f}s, more than archive_timeout allows"
        return result, lost, f"archive_timeout {archive_timeout}s"


def lost_server_60s():
    """The same, with the setting most guides use."""
    return lost_server(60)


def missing_wal():
    """One WAL file is missing from the archive. Postgres will not mention it."""
    with Lab() as lab:
        lab.backup()
        for _ in range(4):
            time.sleep(4)
            lab.sql("SELECT pg_switch_wal()")
        time.sleep(3)
        segments = sorted(p for p in lab.repo.glob(f"archive/{STANZA}/*/*/*") if "backup" not in p.name)
        # Early enough that plenty follows it, late enough that the backup itself is fine.
        first = json.loads(run(*lab.pgbackrest, "--output=json", "info"))[0]["backup"][-1]["archive"]["stop"]
        after = [p for p in segments if p.name[:24] > first]
        after[1].unlink()

        fooled = lab.tools_that_pass()
        result, ids = lab.drill(max_age=8)
        assert ids, f"postgres was expected to open: {result.problems}"
        lost = lab.lost(ids)
        assert lost[0] > 0, "expected missing rows"
        assert not result.ok, "the drill did not notice"
        assert any("newest data" in p for p in result.problems), result.problems
        return result, lost, f"opened normally; pgbackrest {', '.join(fooled) or 'nothing'} passed"


def damaged_backup():
    """Bad disk under the repository: a few bytes of one backup file change."""
    with Lab() as lab:
        lab.backup()
        time.sleep(3)
        before, _ = lab.drill(max_age=60)
        assert before.ok, before.problems  # or a broken lab would look like a caught fault
        files = [p for p in lab.repo.glob(f"backup/{STANZA}/*F/pg_data/**/*") if p.is_file()]
        victim = max(files, key=lambda p: p.stat().st_size)
        with victim.open("r+b") as f:
            f.seek(victim.stat().st_size // 2)
            f.write(b"\xde\xad\xbe\xef")
        result, _ = lab.drill(max_age=60)
        assert not result.ok, "the drill did not notice"
        assert result.rto_seconds == 0, "damaged files were restored as if they were fine"
        return result, None, "refused to restore"


SCENARIOS = [healthy, dropped_table, lost_server, lost_server_60s, missing_wal, damaged_backup]


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("only", nargs="*", choices=[s.__name__ for s in SCENARIOS], metavar="SCENARIO")
    only = p.parse_args().only

    print("| Scenario | Back in | Confirmed rows lost | What happened | Drill says |\n|---|---:|---:|---|---|")
    failed = 0
    for scenario in SCENARIOS:
        if only and scenario.__name__ not in only:
            continue
        name = scenario.__name__.replace("_", " ")
        try:
            result, lost, note = scenario()
        except AssertionError as wrong:
            failed += 1
            print(f"| {name} | | | **LAB FAILED: {wrong}** | |", flush=True)
            continue
        back = f"{result.rto_seconds:.1f} s" if result.rto_seconds else "never"
        rows = "-" if lost is None else f"{lost[0]} ({lost[1]:.1f} s)" if lost[0] else "0"
        print(f"| {name} | {back} | {rows} | {note} | {'ok' if result.ok else result.problems[0]} |", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
