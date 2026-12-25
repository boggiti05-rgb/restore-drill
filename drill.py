"""Restore the latest PostgreSQL backup somewhere disposable and prove it is good.

    drill.py --stanza main --max-age 300

Restores with pgBackRest into a scratch directory, replays the WAL archive,
starts the copy on a private socket, checks it, and deletes it. The live
database is never contacted. Exits 1 if anything is wrong.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

HEARTBEAT = "SELECT extract(epoch FROM max(at)) FROM drill.heartbeat"


class DrillFailed(Exception):
    pass


@dataclass
class Result:
    stanza: str
    ok: bool = False
    problems: list[str] = field(default_factory=list)
    backup: str = ""
    restore_seconds: float = 0.0
    replay_seconds: float = 0.0
    data_age_seconds: float | None = None

    @property
    def rto_seconds(self) -> float:
        return self.restore_seconds + self.replay_seconds


def run(*cmd, **kwargs) -> str:
    """Run a command, or raise DrillFailed with the last thing it said."""
    done = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kwargs)
    if done.returncode:
        said = (done.stderr or done.stdout).strip().splitlines() or ["no output"]
        errors = [line for line in said if "ERROR" in line or "FATAL" in line] or said
        raise DrillFailed(f"{Path(str(cmd[0])).name}: {errors[0].strip()}")
    return done.stdout


class Scratch:
    """A restored copy that nothing outside this process can reach."""

    def __init__(self, pg_bin: Path, workdir: Path | None = None):
        self.bin = pg_bin
        self.root = Path(tempfile.mkdtemp(prefix="drill-", dir=workdir))
        self.data = self.root / "data"
        self.log = self.root / "postgres.log"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if (self.data / "postmaster.pid").exists():
            subprocess.run([self.bin / "pg_ctl", "-D", self.data, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(self.root, ignore_errors=True)

    def restore(self, pgbackrest: list[str], target: str | None):
        self.data.mkdir(mode=0o700)
        cmd = [*pgbackrest, f"--pg1-path={self.data}"]
        # Without this the copy would archive its own WAL into the real repository
        # as soon as it is promoted.
        cmd.append("--archive-mode=off")
        if target:
            cmd += ["--type=time", f"--target={target}", "--target-action=promote"]
        run(*cmd, "restore")

    def start(self, timeout: int):
        """Start with our own settings: the server's may name files or libraries this host lacks."""
        hba = self.root / "hba.conf"
        hba.write_text("local all all trust\n")
        conf = self.root / "postgresql.conf"
        conf.write_text(
            f"data_directory = '{self.data}'\n"
            f"hba_file = '{hba}'\n"
            f"unix_socket_directories = '{self.root}'\n"
            "listen_addresses = ''\n"
            "hot_standby = off\n"  # refuse connections until replay is finished
            "shared_preload_libraries = ''\n"  # no pg_cron: scheduled jobs must not run twice
            "autovacuum = off\n"
        )
        options = f"-c config_file={conf}"
        try:
            run(self.bin / "pg_ctl", "-D", self.data, "-l", self.log, "-t", timeout, "-w", "-o", options, "start")
        except DrillFailed:
            raise DrillFailed(f"postgres did not start: {self.last_words()}") from None

        # pg_ctl counts a server that is still replaying as started, so ask it directly.
        deadline = time.monotonic() + timeout
        while subprocess.run([self.bin / "pg_isready", "-q", "-h", self.root]).returncode:
            if not (self.data / "postmaster.pid").exists():
                raise DrillFailed(f"postgres gave up during replay: {self.last_words()}")
            if time.monotonic() > deadline:
                raise DrillFailed(f"WAL replay did not finish in {timeout}s")
            time.sleep(0.2)

    def last_words(self) -> str:
        log = self.log.read_text().splitlines() if self.log.exists() else []
        fatal = [line.split("FATAL:")[-1].strip() for line in log if "FATAL:" in line and "accepting" not in line]
        return fatal[0] if fatal else "no reason in its log"

    def query(self, sql: str, db: str = "postgres") -> str:
        return run(self.bin / "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", self.root, "-d", db, "-c", sql).strip()

    def stop(self):
        run(self.bin / "pg_ctl", "-D", self.data, "-m", "fast", "-w", "stop")


def drill(
    stanza, pg_bin, *, db="postgres", max_age=300, target=None, timeout=3600, workdir=None, extra=(), inspect=None
):
    """Run one drill. `inspect` gets the running copy, for callers with checks of their own."""
    result = Result(stanza)
    pgbackrest = ["pgbackrest", f"--stanza={stanza}", *extra]
    try:
        info = json.loads(run(*pgbackrest, "--output=json", "info"))
        backups = info[0]["backup"] if info else []
        if not backups:
            raise DrillFailed("the repository has no backups")
        result.backup = backups[-1]["label"]

        with Scratch(pg_bin, workdir) as copy:
            began = time.time()
            clock = time.monotonic()
            copy.restore(pgbackrest, target)
            result.restore_seconds = time.monotonic() - clock

            clock = time.monotonic()
            copy.start(timeout)
            result.replay_seconds = time.monotonic() - clock

            result.problems += check(copy, db, result, began, None if target else max_age)
            if inspect:
                inspect(copy)
            copy.stop()
            result.problems += check_files(copy)
    except DrillFailed as failure:
        result.problems.append(str(failure))
    result.ok = not result.problems
    return result


def check(copy, db, result, began, max_age):
    # Freshness. Replay stops at the first WAL file it cannot find and Postgres
    # opens as if that were the end, so "it started" says nothing about how much
    # is there. Only a timestamp written by the live database does.
    try:
        newest = copy.query(HEARTBEAT, db)
    except DrillFailed as failure:
        yield f"cannot read the heartbeat: {failure}"
    else:
        if not newest:
            yield "the heartbeat table is empty"
        else:
            result.data_age_seconds = began - float(newest)
            if max_age is not None and result.data_age_seconds > max_age:
                yield f"newest data is {result.data_age_seconds:.0f}s old, limit is {max_age}s"

    # Structure. Reads every table and checks each index against its table.
    try:
        run(copy.bin / "pg_amcheck", "-h", copy.root, "--all", "--install-missing", "--heapallindexed")
    except DrillFailed as failure:
        yield f"corruption: {failure}"


def check_files(copy):
    """Verify every page checksum. Needs the copy stopped, and checksums enabled at initdb."""
    control = run(copy.bin / "pg_controldata", copy.data)
    if "checksum version:           0" in control:
        return
    try:
        run(copy.bin / "pg_checksums", "--check", "-D", copy.data)
    except DrillFailed as failure:
        yield f"bad page checksum: {failure}"


def write_metrics(result: Result, path: Path):
    """For node_exporter's textfile collector."""
    label = f'{{stanza="{result.stanza}"}}'
    previous = path.read_text() if path.exists() else ""
    lines = [f"restore_drill_ok{label} {int(result.ok)}", f"restore_drill_last_run_seconds{label} {time.time():.0f}"]
    if result.ok:
        lines += [
            f"restore_drill_last_success_seconds{label} {time.time():.0f}",
            f"restore_drill_rto_seconds{label} {result.rto_seconds:.1f}",
            f"restore_drill_data_age_seconds{label} {result.data_age_seconds or 0:.1f}",
        ]
    else:  # keep the last good numbers, so the alert can tell how long it has been
        kept = ("restore_drill_last_success", "restore_drill_rto", "restore_drill_data_age")
        lines += [line for line in previous.splitlines() if line.startswith(kept)]
    # Rename is atomic: node_exporter must never read half a file.
    partial = path.with_suffix(".tmp")
    partial.write_text("\n".join(lines) + "\n")
    partial.chmod(0o644)
    partial.replace(path)


def find_pg_bin() -> Path:
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin"), key=lambda p: int(p.parent.name))
    if found:
        return found[-1]
    return Path(run("pg_config", "--bindir").strip())


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--stanza", required=True)
    p.add_argument("--db", default="postgres", help="database holding drill.heartbeat")
    p.add_argument("--max-age", type=int, default=300, metavar="SECONDS", help="how old the newest data may be")
    p.add_argument("--target", help="restore to this time instead of the latest, e.g. '2026-12-24 09:14:00+00'")
    p.add_argument("--timeout", type=int, default=3600, help="give up on WAL replay after this many seconds")
    p.add_argument("--workdir", type=Path, help="needs room for a full copy of the database")
    p.add_argument("--pg-bin", type=Path, help="must match the major version of the backup")
    p.add_argument("--metrics", type=Path, help="write Prometheus metrics to this .prom file")
    p.add_argument("--config", help="pgbackrest.conf, if not the default")
    a = p.parse_args()
    if os.geteuid() == 0:
        p.error("run as the postgres user, not root")

    result = drill(
        a.stanza, a.pg_bin or find_pg_bin(), db=a.db, max_age=a.max_age, target=a.target, timeout=a.timeout,
        workdir=a.workdir, extra=[f"--config={a.config}"] if a.config else [],
    )  # fmt: skip
    if a.metrics:
        write_metrics(result, a.metrics)
    print(json.dumps({**asdict(result), "rto_seconds": result.rto_seconds}, indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
