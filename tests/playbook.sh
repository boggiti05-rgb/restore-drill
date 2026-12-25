#!/usr/bin/env bash
# Install everything on this machine with the real playbook, against a real
# cluster, and run the service once. For CI: it takes over the local PostgreSQL.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${CI:-} ]] || { echo "This rewrites /etc and the local PostgreSQL. Set CI=1 if you mean it." >&2; exit 1; }

as_pg() { (cd / && sudo -u postgres "$@"); }

ver=$(find /usr/lib/postgresql -mindepth 1 -maxdepth 1 -printf '%f\n' | sort -n | tail -1)
echo "--- a cluster with archiving on (PostgreSQL $ver)"
sudo tee /etc/pgbackrest.conf >/dev/null <<EOF
[global]
repo1-path=/var/lib/pgbackrest
start-fast=y
[main]
pg1-path=/var/lib/postgresql/$ver/main
EOF
sudo tee "/etc/postgresql/$ver/main/conf.d/archive.conf" >/dev/null <<EOF
archive_mode = on
archive_command = 'pgbackrest --stanza=main archive-push %p'
archive_timeout = 10
EOF
sudo systemctl restart "postgresql@$ver-main"
as_pg pgbackrest --stanza=main stanza-create

echo "--- playbook, twice: the second run must change nothing"
inventory="databases:
  hosts: { localhost: { ansible_connection: local } }
drill:
  hosts: { localhost: { ansible_connection: local } }"
hosts=$(mktemp --suffix=.yaml)
echo "$inventory" >"$hosts"
play=(ansible-playbook -i "$hosts" ansible/playbook.yaml -e stanza=main)
"${play[@]}"
"${play[@]}" | tee second.log
grep -q 'changed=0' second.log && rm second.log

echo "--- one heartbeat, one backup, one drill"
sudo systemctl start drill-heartbeat.service
as_pg pgbackrest --stanza=main --type=full backup
sleep 15
if ! sudo systemctl start restore-drill.service; then
  sudo journalctl -u restore-drill.service --no-pager | tail -40
  exit 1
fi
sudo cat /var/lib/prometheus/node-exporter/restore_drill_main.prom
sudo grep -q 'restore_drill_ok{stanza="main"} 1' /var/lib/prometheus/node-exporter/restore_drill_main.prom
[[ -z $(sudo ls /var/lib/postgresql/drill) ]] || { echo "the drill left files behind" >&2; exit 1; }
