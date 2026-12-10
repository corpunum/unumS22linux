# Runbook: s22-capped-job

Run a long or CPU-heavy job on the S22 under heat and time limits, and benchmark a local LLM there without overheating.
Sources: HANDOVER.md (2026-12-02 to 12-10), tools/hardware/rust-trial/watchdog.sh, tools/hardware/s22-llama-ondemand.py.
`runjob.sh` is NOT in the repo; it lives only on the phone at /srv/s22/rust-trial/runjob.sh.

## 1. When to use
- Any job that keeps a core busy for more than a few seconds (builds, downloads plus unpack, model benchmarks, voice tests).
- The phone has no swap, ~5.3 GB available RAM and BIG-core heat ramps ~19 C/s. Prefer cross-compiling on the rig; the phone has no compiler.
- Do not use it for anything that needs a reboot or flash (needs the orchestrator's go).

## 2. Preflight (all read-only)
1. Temperatures: `ssh s22 'for z in 0 1; do cat /sys/class/thermal/thermal_zone$z/type /sys/class/thermal/thermal_zone$z/temp; done'`
   zone0 = BIG (cpu7 sensor, reacts first), zone1 = MID. Raw value is millidegrees (some sensors tenths of C). Start below 40 C; bench.py waits for < 50 C.
2. Core map: cpu0-3 LITTLE (cool), cpu4-6 MID, cpu7 BIG. Pin load to LITTLE for generic jobs.
3. Memory: `ssh s22 'grep MemAvailable /proc/meminfo'`. Need well over 2 GB free; the bench aborts under 450 MB.
4. Nobody using the assistant: `ssh s22 'ls /run/s22-autosleep/inhibit.d/; ls -t /srv/s22/state/llama-ondemand/ | head'` and check the tail of
   /srv/s22/state/llama-ondemand/turns.jsonl is not recent. UNVERIFIED: exact turns.jsonl freshness rule; ask the orchestrator if in doubt.
5. Autosleep inhibit: a file in /run/s22-autosleep/inhibit.d/ stops the phone suspending and dropping ssh. HANDOVER says its content is a TTL in seconds;
   runjob.sh writes a text line instead (see section 7). Name it uniquely, e.g. `echo 7200 > /run/s22-autosleep/inhibit.d/s-s22linux-NAME`. Remove it when done: `rm -f` that exact path.
6. Watchdog alive: `ssh s22 'kill -0 $(cat /srv/s22/rust-trial/watchdog.pid) && echo alive'`. Since 2026-12-10 it has a boot launcher: `/srv/s22/rust-trial/watchdog-boot.sh` (repo `tools/hardware/rust-trial/watchdog-boot.sh`).
   OpenRC and `/etc/local.d` are NOT run on this phone (PID 1 is native-guardian), so the launcher is called best-effort from `/usr/local/bin/start-persistent-desktop`
   (function `start_optional_watchdog`, next to keepalive; backup `.pre-watchdog-20261210`; rollback = rename the launcher). It starts watchdog.sh only if no live
   watchdog.sh pid is in watchdog.pid, and logs to `logs/boot-launch.log`. The first boot proof is still pending: UNVERIFIED until the next real reboot
   (tested by hand only: already-running, stopped-then-started, run twice = one watchdog).
   Start or restart by hand (idempotent): `ssh s22 'sh /srv/s22/rust-trial/watchdog-boot.sh; tail -1 /srv/s22/rust-trial/logs/boot-launch.log'`

## 3. Generic capped job (runjob.sh + watchdog)
1. Make the job use few cores: `os.sched_setaffinity` in python plus `nice 19`. The Alpine side has NO `taskset` (checked 2026-12-10); it exists only inside
   the speech chroot, which is why s22-say can call `chroot ... taskset -c 5-6`. Use LITTLE cores 0-3. Even 10% duty on cpu7 reached 41 C in 50 s.
2. Run: `ssh s22 'cd /srv/s22/rust-trial && ./runjob.sh NAME CMD ARGS...'` (NAME picks logs/NAME.log).
   runjob.sh writes the inhibit file rust-trial, starts CMD in its own session (`setsid`), writes the group id to job.pid, writes the log path to current.log,
   and removes inhibit file and job.pid on exit. The watchdog watches job.pid.
3. Watchdog limits (milli-C, max over every thermal zone plus battery temp, 1 Hz, each needs 2 consecutive samples):
   pause (SIGSTOP the group) at >= 40 C, resume (SIGCONT) below 38 C, abort at >= 42 C (CONT, TERM, wait up to 10 s, KILL; the watchdog then exits, restart it with `watchdog-boot.sh`).
   A 2-thread BIG burst ramps 25 -> 63 C in 2 s; a 1 Hz sampler cannot stop that, so the CPU cap in step 1 is the real protection.
4. Logs (on the phone):
   - /srv/s22/rust-trial/logs/watchdog.log: `<epoch> OK|WARN max=..C@zone state=idle|run paused=0|1 zone=temp...`, plus PAUSE/RESUME/ABORT lines (also copied to the job log).
   - /srv/s22/state/watchdog-signals.log: every signal (`SIG name target= rc= why=`), `STAT` = 1 Hz /proc/PID/stat of the job, `CHILD pid= st= comm=` for every process in the job's group/session. Rotates at 2 MiB to .1.
   - /srv/s22/rust-trial/logs/NAME.log: job output, `== NAME start/end rc=`.
5. Read the result: `ssh s22 'grep -c " WARN " /srv/s22/rust-trial/logs/watchdog.log; grep -E "PAUSE|ABORT" /srv/s22/rust-trial/logs/watchdog.log | tail; grep -c " SIG " /srv/s22/state/watchdog-signals.log'`
   Peak: `grep -o "max=[0-9.]*" logs/watchdog.log | sort -t= -k2 -n | tail -1` over the run window. Old ABORT lines (12-03, 63 C) are history, filter by epoch.
6. Known clean baselines: 1-2 LITTLE threads, nice 19, 630 s: peak 36-37 C, no PAUSE.

## 4. Benchmark an LLM (phone, root)
1. Hard-link the .gguf into /srv/s22/gpu-compat-20260921/llama-vulkan/models-bench/ (`ln`, same filesystem) and keep it in /srv/s22/models-bench/.
2. Speed: `cd /srv/s22/models-bench && python3 bench.py FILE.gguf vk1 --pp 512 --tg 128 --tag NAME` (default tg 64, abort 66).
   Profiles: `cpu2` = 2 threads cpu4-6, CPU only (`-dev none`); `vk` = 2 threads cpu4-6 + Vulkan (`-ngl 99`); `vk1` = 1 thread cpu4 + Vulkan. cpu3/cpu4/cpu4c also exist.
   cpu4 max freq is capped to 1.8 GHz during the run and restored. Vulkan profiles run with `--sys` (without it the GPU is silently not found).
   Guards: waits until BIG and MID < 50 C (900 s max), kills its own child at BIG > 66 C (69 C for vk*), aborts under 450 MB MemAvailable, 1800 s timeout.
   Results append to results/bench.jsonl (peakBIG, rss_peak_mb, memavail_min_mb, rows avg_ts = tok/s). Batches: `python3 queue.py FILE.jsonl` (create /srv/s22/models-bench/STOP to halt).
3. Side-port instance of the on-demand wrapper (never the production port 8090/8091): copy tools/hardware/s22-llama-ondemand.py to
   /srv/s22/models-bench/guardtest/s22-llama-ondemand and start it like run_guardtest.sh does:
   `env S22_LLAMA_PORT=8190 S22_LLAMA_BACKEND_PORT=8191 S22_LLAMA_STATE=$ST S22_LLAMA_CPUS=4 S22_LLAMA_MID_CAP=1 S22_LLAMA_BACKEND_ARGV='[...json argv...]' setsid python3 s22-llama-ondemand serve --idle-s 600`
   Guard env: S22_LLAMA_GUARD (0 = off), PACE_C 62, PACE_MAX_S 20, PAUSE_C 69, RESUME_C 63, PAUSE_MAX_S 45, HOLD_S 120, TEMP_PATHS (tests). Copy the argv from guardtest/run_guardtest.sh.
   Use a fresh state dir per run. Stop it with one SIGTERM to its exact pid; it exits in ~10 s (backend SIGKILL escalation).
4. Voice-turn driver (LLM + Piper overlapped, 12 turns EN/GR): `VT=V3 python3 guardtest/voice_driver.py OUT.jsonl` (wrapper script guardtest/run_voice2.sh sets inhibit).
   It has a 1 Hz watcher and a hard stop at zone0 >= 80 C. V1/V2/V3 = Piper variants; V3 = 2 threads on cpus 5-6. voice_driver_prod.py drives the production paths.
5. Quality / soak: quality_v2.py (15 prompts, 1 Hz guard thread, kills only its own server at zone0 >= 69 C), soak_v3.py S3,S4 (300 s continuous / paced). Do not reuse quality.py or quality_nt.py (they check temperature every 8 tokens).
6. Results: /srv/s22/models-bench/results/*.jsonl (bench, quality-*, soak-*, e2e-*) and guardtest/results/. Copy off the phone; the repo gets only summaries in HANDOVER.

## 5. Hard rules
- Never kill by process name (`pkill`, `pgrep -f`, `grep` of a name in your own ssh command line kills your session). Use exact PIDs.
- Never use `--mlock`. A 7-9 GB mmap with no swap can OOM OpenUnum/phoned; recovery is a reboot only.
- Leave production alone: ports 8090/8091, /srv/s22/hardware/bin/*, /srv/s22/state/keepalive/config.json, the production llama and Piper paths.
- At most ONE restart of a keepalive-managed service (kill its exact PID once, wait for health); repeated kills hit its restart limit.
- No reboot, flash or `s22-reboot` without the orchestrator's go. Recovery, if ever needed: `s22-reboot recovery` only.
- A 1 Hz temperature watcher must cover EVERY heavy step, including speech synthesis (Piper), not only the LLM request loop.
- Downloads: cap at 3 MB/s (`curl --limit-rate 2900k`, resumable with `-C -`), sequential. A rustup download at ~21 MB/s tripped the watchdog.
- Do not touch Ally, llama-obliterated, or other devices' files. Never read debugfs gpio (reboots the phone).

## 6. Known traps
- Thinking mode eats the token budget: send `chat_template_kwargs {"enable_thinking": false}` (does not help LFM2.5-2.6B).
- Piper with 4 threads reaches 86-88 C; use 2 threads pinned to cpus 5-6 (production s22-say now does).
- Checking temperature only between requests is not a guard (a 73 C and an 86 C breach happened that way); sample at 1 Hz in a thread.
- Low quants are not faster on this phone (Q3/IQ3 slower than Q4_0, they only save RAM).
- The wrapper forces `-t 2` on the production port; use `--threads` in the backend argv.
- keepalive passes no env to the wrapper, so S22_LLAMA_CPUS only works on side ports; production pins cpu4 with a python `sched_setaffinity` exec prefix.
- Load average ~15 at idle is normal (D-state vendor threads); look at CPU idle.
- The old SIGSTOP of an earlier job was never reproduced; the abort path sends CONT first.
- A leftover process was seen once 2 s after a wrapper SIGTERM mid-stream (cmdline not captured). Check `ps` for strays after each side-port stop.

## 7. Cleanup and record
1. `rm -f` your inhibit file; confirm `ls /run/s22-autosleep/inhibit.d/`. runjob.sh removes its own (rust-trial).
2. Stop every side instance by exact pid (one SIGTERM, wait 15 s) and confirm no stray: `ssh s22 'ps -eo pid,stat,args | grep "[l]lama-server"'`.
3. Restore anything you changed (cpu4 scaling_max_freq should read as before; bench.py restores it), remove job.pid, delete big temporary files.
4. Confirm temperature is back near idle (~30 C) and production health: `curl -s 127.0.0.1:8090/health` on the phone.
5. HANDOVER entry: date, session, job and limits, peak temp per zone, WARN/PAUSE/ABORT counts, SIG count, result file paths, anything left on the phone,
   open doubts marked UNVERIFIED, and whether the watchdog is still running (boot launcher installed 12-10, boot proof UNVERIFIED until a real reboot). Never put hostnames, IPs or tokens in it.
