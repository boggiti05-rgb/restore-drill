# restore-drill

[![ci](https://github.com/boggiti05-rgb/restore-drill/actions/workflows/ci.yaml/badge.svg)](https://github.com/boggiti05-rgb/restore-drill/actions/workflows/ci.yaml)

Every night this restores the latest PostgreSQL backup somewhere disposable, replays the archive,
and checks what is actually in it. If the backup is bad you hear about it that morning, not on the
day you need it.

## Why a full restore

Delete one WAL file from a pgBackRest archive and try to restore. Postgres replays up to the hole,
decides that must be the end, and opens. No error. Queries work. Everything after the hole is gone.

In the test here that was 1,611 rows the server had confirmed. And with the file missing,
`pgbackrest info`, `check` and `verify` all still passed (version 2.50).

The drill notices because the live database writes a timestamp every minute. If the newest timestamp
in the restored copy is too old, something is missing, whatever the tools say.

## What it does with a broken database

`lab.py` starts a real PostgreSQL with a client writing about 100 rows a second and noting every
commit the server confirms. Then it breaks something, restores, and compares the two.

| What broke | Confirmed rows lost | What the drill said |
|---|---:|---|
| Nothing | - | ok |
| Someone dropped a table; restore to the moment before | 0 | ok |
| Server and disk gone, `archive_timeout` 5 s | 323 (3.4 s) | ok, within the limit |
| Server and disk gone, `archive_timeout` 60 s | 4,554 (48 s) | ok, within the limit |
| **One WAL file missing from the archive** | **1,611 (17 s, and growing)** | **newest data is 17s old, limit is 8s** |
| A few bytes of the backup changed | nothing restored | pgbackrest: zlib data error |

[This run](https://github.com/boggiti05-rgb/restore-drill/actions/runs/51695468752), PostgreSQL 16. CI repeats it on every push and every Monday. The database is
tiny, so the restore times only show that it came back. Yours depend on size, and the drill
measures them.

The two lost-server rows are the same accident with a different `archive_timeout`. That setting is
your data loss, near enough: Postgres hands a WAL file to the archive when it is full or when the
timeout passes, and whatever is in the unfinished one dies with the server. If losing up to a minute
is not acceptable, a shorter timeout helps a bit and a synchronous replica fixes it.

## Running it

Try the lab (Ubuntu 24.04, any user but root, takes four minutes):

```bash
sudo apt install postgresql pgbackrest python3-psycopg
python3 lab.py
```

One drill against a real repository, as `postgres`, on a host that is not the database server:

```bash
python3 drill.py --stanza main --max-age 300
```

Nightly, with the heartbeat installed on the databases:

```bash
ansible-playbook -i inventory ansible/playbook.yaml -e stanza=main
```

It writes metrics for node_exporter, and `alerts.yaml` has the rules: the drill failed, the drill has
not passed for two days, or nothing is reporting. [docs/runbook.md](docs/runbook.md) covers those,
and what to do when the server really is gone.

## Decisions

- **The copy never archives.** A restored database that gets promoted starts writing its own WAL to
  the repository it came from. `--archive-mode=off` stops that, and forgetting it is an easy way for
  a restore test to damage the backups it is testing.
- **It starts with its own config, not the server's.** No network, no preloaded libraries. Otherwise
  a copy with pg_cron in it would run last night's jobs again.
- **`pg_ctl` saying "started" is not enough.** It returns while WAL is still being replayed, so the
  drill waits until the copy accepts connections.
- **A failed run keeps the last good numbers.** The alert needs to know how long it has been.
- **`pg_amcheck` and page checksums run on the copy**, where nobody minds the load.

## Limits

- The drill host needs disk for a whole copy of the database, and the same major version.
- It proves last night's backup, not tonight's.
- It checks that data is recent and undamaged, not that it is right. A bad `UPDATE` restores perfectly.
- pgBackRest only. RDS keeps its backups to itself: there the same idea means restoring to a new
  instance and running the same heartbeat query.
