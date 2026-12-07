#!/bin/bash
# Configure a workstation database from the Debian package postinst.
set -euo pipefail
umask 077

die() { printf 'RP1 长期库配置失败：%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die '请在工位账号下用 sudo apt install 安装应用包。'

app_root=/opt/rp1-monitor-app
app_python="$app_root/venv/bin/python"
sql_dir="$app_root/source/deploy/postgres"
pg_version=16
cluster=rp1monitor
cluster_name="$pg_version/$cluster"
port=55434
pg_dir="/etc/postgresql/$cluster_name"
socket_dir=/var/run/postgresql
psql="/usr/lib/postgresql/$pg_version/bin/psql"

installer_uid=${SUDO_UID:-${PKEXEC_UID:-0}}
if [[ $installer_uid == 0 ]]; then
    # Graphical package managers and unattended configuration may omit the UID.
    mapfile -t candidates < <(awk -F: '$3 >= 1000 && $3 < 60000 && $6 ~ /^\// && $7 !~ /\/(false|nologin)$/ {print $3}' /etc/passwd)
    [[ ${#candidates[@]} == 1 ]] || die '无法确定工位账号。请用实际运行 RP1 的账号执行 sudo dpkg --configure rp1-monitor-app。'
    installer_uid=${candidates[0]}
fi
[[ $installer_uid =~ ^[1-9][0-9]*$ ]] || die '无法识别安装用户。'
account=$(getent passwd "$installer_uid") || die '无法查找安装用户。'
IFS=: read -r station_user _ station_uid _ _ station_home _ <<< "$account"
[[ $station_uid == "$installer_uid" && $station_user =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ && $station_home == /* ]] ||
    die '当前账号无法用于 PostgreSQL 本机认证映射。'

# The workstation user owns only this data directory, never application code.
install -d -m 0700 -o "$station_user" "$app_root/config"
station_config() {
    runuser -u "$station_user" -- env -i HOME="$station_home" PATH=/usr/bin:/bin \
        XDG_DATA_HOME="${XDG_DATA_HOME:-}" RP1_MONITOR_HOME="${RP1_MONITOR_HOME:-}" \
        "$app_python" -I - "$1" "$socket_dir" "$port" <<'PY'
import os
import sys
from pathlib import Path

from rp1_monitor.cli import private_write
from rp1_monitor.station import prepare_state

mode, socket_dir, port = sys.argv[1:]
data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
monitor_home = Path(os.environ.get('RP1_MONITOR_HOME') or data_home / 'rp1-monitor-app')
station_dir = monitor_home / 'station'
config = station_dir / 'postgres-url.txt'
if config.exists() or config.is_symlink():
    print(f'RP1 长期库保留已有配置 {config}')
elif mode == 'check':
    prepare_state(station_dir)
    print('setup')
else:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import URL

    url = URL.create('postgresql+psycopg', username='rp1_pc_api', database='rp1_monitor',
                     query={'host': socket_dir, 'port': port})
    engine = create_engine(url, connect_args={'connect_timeout': 5})
    with engine.connect() as conn:
        for table in ('monitor_robots', 'monitor_recordings', 'monitor_recording_samples'):
            conn.execute(text(f'SELECT 1 FROM {table} LIMIT 1'))
        if not conn.scalar(text("""
            SELECT has_table_privilege(current_user, 'monitor_recordings', 'INSERT')
               AND has_table_privilege(current_user, 'monitor_recording_samples', 'INSERT')
        """)):
            raise SystemExit('RP1 应用账号缺少保存监控记录的权限。')
    engine.dispose()
    try:
        private_write(config, url.render_as_string(hide_password=False) + '\n')
    except FileExistsError:
        print(f'RP1 长期库保留已有配置 {config}')
    else:
        print(f'RP1 数据库与记录表验证通过，已写入 {config}')
PY
}

cd /
result=$(station_config check)
if [[ $result != setup ]]; then
    printf '%s\n' "$result"
    exit 0
fi

migrations=()
for step in 001_schema 002_permissions 004_admin 005_robot_configuration 006_monitor_recordings; do
    migration="$sql_dir/$step.review.sql"
    [[ -r $migration ]] || die "安装包缺少 $migration。"
    migrations+=("$migration")
done

cluster_owner="$pg_dir/.rp1-station-user"
if [[ -d $pg_dir ]]; then
    [[ -f $cluster_owner && ! -L $cluster_owner && $(<"$cluster_owner") == "$station_user" ]] ||
        die '同名数据库集群已存在，且未登记给当前工位账号。'
else
    if pg_lsclusters -h | awk -v port="$port" '$3 == port {found = 1} END {exit !found}' ||
        [[ -n $(ss -Hln "sport = :$port") || -e $socket_dir/.s.PGSQL.$port ]]; then
        die "专用端口号 $port 已被占用。"
    fi
    pg_createcluster --start-conf=auto --port "$port" --socketdir "$socket_dir" --encoding=UTF8 \
        "$pg_version" "$cluster" -- --auth-local=peer --auth-host=scram-sha-256
    (set -o noclobber; printf '%s\n' "$station_user" > "$cluster_owner")
fi

[[ $(pg_conftool -s "$pg_version" "$cluster" show port) == "$port" &&
   $(pg_conftool -s "$pg_version" "$cluster" show unix_socket_directories) == "$socket_dir" ]] ||
    die '专用集群的端口或 Unix 套接字目录发生变化。'

pg_conftool "$pg_version" "$cluster" set listen_addresses ''
pg_conftool "$pg_version" "$cluster" set cluster_name "$cluster_name"
runuser -u postgres -- tee "$pg_dir/pg_hba.conf" >/dev/null <<'HBA'
local all         postgres   peer
local rp1_monitor rp1_pc_api peer map=rp1station
HBA
printf 'rp1station %s rp1_pc_api\n' "$station_user" | runuser -u postgres -- tee "$pg_dir/pg_ident.conf" >/dev/null

pg_admin() {
    runuser -u postgres -- env -i PATH=/usr/bin:/bin "$psql" -X -w -v ON_ERROR_STOP=1 \
        -h "$socket_dir" -p "$port" -U postgres "$@"
}

cluster_action=start
if pg_ctlcluster "$pg_version" "$cluster" status >/dev/null; then
    # cluster_name and listen_addresses only change at server startup.
    cluster_action=restart
fi
if ! pg_ctlcluster "$pg_version" "$cluster" "$cluster_action"; then
    tail -n 25 "/var/log/postgresql/postgresql-$pg_version-$cluster.log" >&2 || true
    die "无法启动专用数据库 $cluster_name。"
fi
identity=$(pg_admin -d postgres -Atc "SELECT current_setting('config_file'), current_setting('cluster_name'), current_setting('listen_addresses')")
[[ $identity == "$pg_dir/postgresql.conf|$cluster_name|" ]] || die '专用数据库身份或监听配置与预期不一致。'

pg_admin -d postgres -q <<'SQL'
SELECT 'CREATE DATABASE rp1_monitor'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'rp1_monitor')
\gexec
SQL

if [[ $(pg_admin -d rp1_monitor -Atc "SELECT to_regnamespace('rp1_monitor') IS NOT NULL") == f ]]; then
    {
        sed -E '/^(BEGIN|COMMIT);[[:space:]]*$/d' "${migrations[@]}"
        cat <<'SQL'
CREATE ROLE rp1_pc_api LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS CONNECTION LIMIT 10;
GRANT rp1_monitor_app TO rp1_pc_api;
ALTER ROLE rp1_pc_api SET search_path = rp1_monitor, pg_catalog;
ALTER ROLE rp1_pc_api SET statement_timeout = '15s';
ALTER ROLE rp1_pc_api SET idle_in_transaction_session_timeout = '30s';
SQL
    } | pg_admin -d rp1_monitor -q --single-transaction -f -
fi

station_config write
