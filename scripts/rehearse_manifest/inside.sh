#!/bin/sh
set -eu
umask 022
APP=/svr/dashboard-nagios
LIB=/usr/local/libexec/nagios-release
mkdir -p "$APP" "$LIB/release_tools" /usr/local/sbin /work /tmp/legacy
tar -xf /lab/app.tar -C "$APP"
cd "$APP"
rm -f blueprints/intensive.py services/intensive-worker.initd services/intensive_db.py \
    static/css/intensive.css static/js/intensive.js templates/intensive.html
mkdir -p static/assets/sound
head -c 4096 /dev/urandom > static/assets/sound/alarm_down_bhome.wav
printf '<p>old</p>\n' > templates/users_old.html
printf 'stray operator file\n' > 'templates/ne.ai@bnet.id'
# Publisher inventory rejects group/other-writable directories (tar extract can leave them).
find "$APP" -type d -exec chmod go-w {} +
find "$APP" -type f -exec chmod go-w {} +
# Restore executable bits used by the Production inventory.
chmod 755 services/async_proxy.py services/nagios_poller.py services/nagios-poller.initd \
    services/nagios-proxy.initd 2>/dev/null || true
tar -xf /lab/legacy.tar -C /tmp/legacy
for name in __init__ builder cohorts common entry guard_entry publisher runtime; do
    install -m 644 "/tmp/legacy/release_tools/phase_s3/$name.py" "$LIB/release_tools/$name.py"
done
install -m 644 /tmp/legacy/release_tools/phase_s3/entry.py "$LIB/entry.py"
install -m 644 /tmp/legacy/release_tools/phase_s3/guard_entry.py "$LIB/guard_entry.py"
install -m 755 /tmp/legacy/scripts/nagios-release-approved /usr/local/sbin/nagios-release-approved
install -m 755 /tmp/legacy/scripts/nagios-release-startup-guard /usr/local/sbin/nagios-release-startup-guard
python3 -m pip install --quiet --disable-pip-version-check --no-index --no-deps /lab/orjson-3.13.0-*.whl
cat > /usr/local/bin/docker <<'EOF'
#!/bin/sh
i=0
while [ "$i" -lt 15 ]; do printf 'nagios-ldap:latest fixture-%02d\n' "$i"; i=$((i+1)); done
EOF
chmod 755 /usr/local/bin/docker
for svc in nagios-poller nagios-proxy dashboard-nagios; do
    case "$svc" in
      nagios-poller) script="other_service_fixture.py $APP/services/nagios_poller.py";;
      nagios-proxy) script="other_service_fixture.py $APP/services/async_proxy.py";;
      dashboard-nagios) script="dashboard_fixture.py $APP/app.py";;
    esac
    cat > "/etc/init.d/$svc" <<EOF
#!/sbin/openrc-run
command="/usr/bin/python3"
command_args="-B /repo/scripts/rehearse_manifest/$script"
command_background="yes"
pidfile="/run/$svc.pid"
directory="$APP"
output_log="/tmp/$svc.stdout"
error_log="/tmp/$svc.stderr"
EOF
    if test "$svc" != nagios-proxy; then
        printf '\nstart_pre() { /usr/local/sbin/nagios-release-startup-guard; }\n' >> "/etc/init.d/$svc"
    fi
    chmod 755 "/etc/init.d/$svc"
done
# OpenRC in Docker cannot manage host cgroups; supervise processes without them.
if grep -q '^rc_cgroup_mode=' /etc/rc.conf 2>/dev/null; then
    sed -i 's/^rc_cgroup_mode=.*/rc_cgroup_mode="off"/' /etc/rc.conf
else
    printf 'rc_cgroup_mode="off"\n' >> /etc/rc.conf
fi
mkdir -p /run/openrc
touch /run/openrc/softlevel
# Secondary address used as the "LAN" canary; root loopback to 127.0.0.1 stays exempt.
ip addr add 203.0.113.10/32 dev lo 2>/dev/null || true
openrc default >/tmp/openrc.log 2>&1
git clone -q /lab/repo.bundle /work/repo
git -C /work/repo -c advice.detachedHead=false checkout -q -B rehearsal "$RUNTIME_REF"
git -C /work/repo config user.email rehearsal@localhost
git -C /work/repo config user.name rehearsal
python3 -B /repo/scripts/rehearse_manifest/rehearse.py
