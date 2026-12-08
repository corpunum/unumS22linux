#!/bin/sh
# watchdog.sh: 1 Hz thermal sampler for the rust trial.
# Job pgid/pid in $D/job.pid, job log path in $D/current.log.
# Thresholds (mC): pause >=40000, resume <38000, abort >=42000; each needs 2 consecutive samples.
D=/srv/s22/rust-trial
WDLOG=$D/logs/watchdog.log
PIDF=$D/job.pid
CURF=$D/current.log
SIGLOG=/srv/s22/state/watchdog-signals.log   # every signal sent + 1 Hz /proc/PID/stat of the job
SIGMAX=2097152; tick=0
# kids PID: log state letter + comm of every other process whose pgrp or session is PID (setsid job)
kids() { for _f in /proc/[0-9]*/stat; do
    read -r _l < $_f 2>/dev/null || continue
    _c=${_l#*\(}; _c=${_c%\)*}; set -- $1 ${_l##*\) }   # $1=PID $2=state $3=ppid $4=pgrp $5=sess
    _p=${_f#/proc/}; _p=${_p%/stat}
    [ "$_p" != "$1" ] && { [ "$4" = "$1" ] || [ "$5" = "$1" ]; } && echo "$now CHILD pid=$_p st=$2 comm=$_c" >> $SIGLOG
  done; }
echo $$ > $D/watchdog.pid
# sig NAME TARGET WHY: send a signal and log it (time, signal, target, rc, why)
sig() { kill -$1 -- $2 2>/dev/null; _rc=$?; echo "$(date +%s) SIG $1 target=$2 rc=$_rc why=$3" >> $SIGLOG; return $_rc; }
paused=0; hot_n=0; abort_n=0; cool_n=0
# raw <1000 = tenths of C, else millidegrees C; result in mC
norm() { if [ "$1" -lt 1000 ]; then echo $(( $1 * 100 )); else echo "$1"; fi; }
fmt() { echo "$(( $1 / 1000 )).$(( ($1 % 1000) / 100 ))"; }
while :; do
  now=$(date +%s)
  line=""; max=0; maxn=none
  for z in /sys/class/thermal/thermal_zone*; do
    [ -r "$z/temp" ] || continue
    v=$(cat "$z/temp" 2>/dev/null)
    case $v in ""|*[!0-9]*) continue;; esac
    mc=$(norm "$v")
    n=$(cat "$z/type" 2>/dev/null); n=${n:-$(basename "$z")}
    line="$line $n=$(fmt "$mc")"
    if [ "$mc" -gt "$max" ]; then max=$mc; maxn=$n; fi
  done
  v=$(cat /sys/class/power_supply/battery/temp 2>/dev/null)
  case $v in ""|*[!0-9]*) ;; *)
    mc=$(norm "$v"); line="$line bat_ps=$(fmt "$mc")"
    if [ "$mc" -gt "$max" ]; then max=$mc; maxn=bat_ps; fi ;;
  esac
  pid=$(cat $PIDF 2>/dev/null)
  jl=$(cat $CURF 2>/dev/null)
  state=idle
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    state=run
    read -r st < /proc/$pid/stat 2>/dev/null && echo "$now STAT $st" >> $SIGLOG
    kids $pid
    if [ "$max" -ge 42000 ]; then abort_n=$((abort_n+1)); else abort_n=0; fi
    if [ "$max" -ge 40000 ]; then hot_n=$((hot_n+1)); else hot_n=0; fi
    if [ "$max" -lt 38000 ]; then cool_n=$((cool_n+1)); else cool_n=0; fi
    tag=OK; [ "$max" -ge 40000 ] && tag=WARN
    echo "$now $tag max=$(fmt "$max")C@$maxn state=$state paused=$paused$line" >> $WDLOG
    if [ "$abort_n" -ge 2 ]; then
      m="$now ABORT max=$(fmt "$max")C@$maxn pid=$pid"
      echo "$m" >> $WDLOG; [ -n "$jl" ] && echo "$m" >> "$jl"
      sig CONT -$pid abort; sig TERM -$pid abort
      i=0; while kill -0 $pid 2>/dev/null && [ $i -lt 10 ]; do sleep 1; i=$((i+1)); done
      sig KILL -$pid abort-timeout
      echo "$(date +%s) ABORT done (KILL sent if still alive)" >> $WDLOG
      exit 3
    fi
    if [ "$paused" -eq 0 ] && [ "$hot_n" -ge 2 ]; then
      if sig STOP -$pid hot; then
        paused=1; state=PAUSED
        m="$now PAUSE max=$(fmt "$max")C@$maxn"; echo "$m" >> $WDLOG; [ -n "$jl" ] && echo "$m" >> "$jl"
      fi
    elif [ "$paused" -eq 1 ] && [ "$cool_n" -ge 2 ]; then
      if sig CONT -$pid cool; then
        paused=0; state=run
        m="$now RESUME max=$(fmt "$max")C@$maxn"; echo "$m" >> $WDLOG; [ -n "$jl" ] && echo "$m" >> "$jl"
      fi
    fi
    [ "$paused" -eq 1 ] && state=PAUSED
  else
    paused=0; hot_n=0; abort_n=0; cool_n=0
    echo "$now $( [ "$max" -ge 40000 ] && echo WARN || echo OK ) max=$(fmt "$max")C@$maxn state=idle$line" >> $WDLOG
  fi
  tick=$((tick+1))
  if [ $((tick % 60)) -eq 0 ] && [ "$(wc -c < $SIGLOG 2>/dev/null || echo 0)" -gt $SIGMAX ]; then mv -f $SIGLOG $SIGLOG.1; fi
  sleep 1
done
