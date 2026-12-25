# Runbook

Commands assume Debian or Ubuntu, PostgreSQL 16 and a stanza called `main`.

- [The server is gone](#the-server-is-gone)
- [Someone deleted data](#someone-deleted-data)
- [The drill failed](#the-drill-failed)
- [The drill is overdue](#the-drill-is-overdue)

## The server is gone

1. Say so, and keep the application away from the database until step 5.
2. On a new host, install the **same major version** and pgBackRest, and copy `pgbackrest.conf`.
3. Restore everything the archive has:
   ```bash
   sudo systemctl stop postgresql@16-main
   sudo -u postgres find /var/lib/postgresql/16/main -mindepth 1 -delete   # new host only
   sudo -u postgres pgbackrest --stanza=main restore
   sudo systemctl start postgresql@16-main
   ```
4. **Find out how much is missing before anyone uses it.** Postgres opens whether or not the archive
   was complete.
   ```bash
   sudo -u postgres psql -c "SELECT pg_is_in_recovery(), max(at) AS newest, now() - max(at) AS gap FROM drill.heartbeat"
   ```
   Wait until `pg_is_in_recovery` is `f`. The gap should be the outage plus at most `archive_timeout`
   and a minute. If it is more, WAL is missing. Stop, and look for the file: another repository, the
   old server's `pg_wal`, a replica. Once the application writes to this copy, those rows cannot be
   put back by replay.
5. Let the application in.
6. Take a full backup now. The restore started a new timeline.

## Someone deleted data

Do not restore over the live database: that throws away everything written since. Restore a copy next
to it and carry the missing rows across.

1. Find the time, from the application or the Postgres log. Pick a moment **before** it, and always
   include the UTC offset.
2. On a host with enough disk:
   ```bash
   sudo -u postgres mkdir -m 700 /var/lib/postgresql/rescue
   sudo -u postgres pgbackrest --stanza=main --pg1-path=/var/lib/postgresql/rescue \
     --archive-mode=off --type=time --target='2026-12-24 09:14:00+00' --target-action=promote restore
   ```
   `--archive-mode=off` matters. Without it the copy writes its own WAL into the real repository.
3. Start it on another port, then copy the table back:
   ```bash
   sudo -u postgres /usr/lib/postgresql/16/bin/pg_ctl -D /var/lib/postgresql/rescue \
     -o "-c config_file=/etc/postgresql/16/main/postgresql.conf -c data_directory=/var/lib/postgresql/rescue -c port=5499 -c external_pid_file=" -w start
   sudo -u postgres pg_dump -p 5499 -t orders DBNAME | sudo -u postgres psql -v ON_ERROR_STOP=1 DBNAME
   ```
   If the table still exists, dump it under another name and merge by hand.
4. Stop the copy and delete it.

## The drill failed

Assume there is no usable backup until you know otherwise.

1. **Take a new full backup first.** The live database is still fine, so this limits the damage
   whatever the cause:
   ```bash
   sudo -u postgres pgbackrest --stanza=main --type=full backup
   ```
2. Read the reason: `journalctl -u restore-drill -n 50`

| It says | Meaning | Do |
|---|---|---|
| `newest data is …s old` | A gap in the WAL archive, archiving has stopped, or the heartbeat has | Check `pg_stat_archiver` and `drill-heartbeat.timer`. If both are healthy it is a gap, and the new backup starts a clean chain. |
| `postgres did not start` | A setting, a missing library, or WAL the backup itself needs | The message after the colon is Postgres's own |
| `pgbackrest: ERROR` | The repository is damaged or unreachable | Suspect the disk or bucket. Move the repository, not only the backup. |
| `corruption` or `bad page checksum` | The copy is damaged, and the live database may be too | Run `pg_amcheck` on the live server. Keep the older backups: turn off expiry until this is understood. |

3. Run the drill again: `sudo systemctl start restore-drill`

## The drill is overdue

It has not passed for two days, or nothing is reporting.

```bash
systemctl list-timers restore-drill.timer
systemctl status restore-drill.service
df -h /var/lib/postgresql/drill
```

Usually the disk: a drill needs room for a whole copy of the database.
