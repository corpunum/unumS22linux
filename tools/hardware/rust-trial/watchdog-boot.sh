#!/bin/sh
# watchdog-boot.sh: start the heat watchdog (watchdog.sh) at boot, or by hand after an ABORT.
# Installed at /srv/s22/rust-trial/watchdog-boot.sh. Called best-effort from
# /usr/local/bin/start-persistent-desktop (next to start_optional_keepalive); OpenRC and
# /etc/local.d are NOT run on this phone. Safe to run any time: does nothing if a live
# watchdog.sh is already recorded in watchdog.pid. Log: logs/boot-launch.log.
D=/srv/s22/rust-trial
LOG=$D/logs/boot-launch.log
LOCK=/run/watchdog-boot.lock
log() { echo "$(date +%s) $*" >> $LOG; }
is_wd() { # PID: alive and its cmdline is a watchdog.sh
  [ -n "$1" ] && kill -0 "$1" 2>/dev/null && tr '\0' ' ' < /proc/$1/cmdline 2>/dev/null | grep -q 'watchdog\.sh'
}
mkdir -p $D/logs
i=0; until mkdir $LOCK 2>/dev/null; do
  i=$((i+1)); [ $i -ge 10 ] && { log "lock busy, giving up"; exit 0; }; sleep 1
done
trap 'rmdir $LOCK 2>/dev/null' EXIT
pid=$(cat $D/watchdog.pid 2>/dev/null)
if is_wd "$pid"; then log "already running pid=$pid"; exit 0; fi
cd $D || exit 1
setsid nohup sh $D/watchdog.sh </dev/null >/dev/null 2>&1 &
i=0; while [ $i -lt 15 ]; do
  sleep 0.2 2>/dev/null || sleep 1
  new=$(cat $D/watchdog.pid 2>/dev/null)
  if [ "$new" != "$pid" ] && is_wd "$new"; then log "started pid=$new (old pid file: ${pid:-none})"; exit 0; fi
  i=$((i+1))
done
log "start FAILED: no live watchdog.sh pid after 3 s"
exit 1
