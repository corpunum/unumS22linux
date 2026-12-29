# HANDOVER: unumS22linux

The Samsung Galaxy S22 (Exynos 2200, vendor 5.10 kernel) running native Linux as Unum's voice, camera and UI
device. This file is what the next agent needs to continue. Keep it short and current; history goes to
`docs/HISTORY.md` and `STATUS.md`.

Owner session: `s-s22linux` (Claude Code, long-lived). Orchestrator: `corpunum-82`.
**This repo is PUBLIC:** no host names, IPs, phone numbers or other PII. Run gitleaks before every push.
Private access details (tailnet name, SSH options, allowlists) live in an untracked `local.env`
(see `s22-local.env.example`) and in the owner's private notes, never here.

## RESUMED 2026-12-29 13:15 EET (rig restart, session-spawn) - read this before STATE NOW
- The 12-10 pause is over. The phone did not reboot (up 47 days), so the watchdog boot launcher's boot proof is STILL pending.
- Phone checked 12-29: llama wrapper = main (md5 66fc693b), `/health` ok, OpenUnum healthy, 25 C, no inhibit file.
- Merged to main on 12-10 after the pause: watchdog log rotation (d0c17bd6) and opt-in `S22_LOUDNORM_SKIP_FIRST` in s22-say (c19b2eef).
  - Rotation DEPLOYED 12-29 (backup `watchdog.sh.bak-20261229`; old 129 MB log kept as `logs/watchdog.log.pre-rotation-20261229.gz`, 6 MB; watchdog pid 19749).
  - The s22-say change is NOT on the phone (opt-in, off by default, so nothing is lost).
- NOT on main: 81d1838f, 0fccddb8 (branch feat/lane14-...-20261226) and 18f7a843 (boost/s22-wave8c-20261227): s22d, uplink, TTS hardening. Not deployed by this session; unumship queue for this repo is empty. s-s22linux is reviewing them (read-only) on 12-29.

### Review of the unmerged commits (12-29, read-only, host tests pass, no merge conflicts)
- 81d1838f: OK to merge (minor: `task.get` marks done on any assistant message, maybe an interim one).
- 0fccddb8: FIX FIRST. (1) HIGH `tools/hardware/network/s22-uplink-failover.py:296-307,744`: one missed phone status during a USB failover moves the default route from usb0 to the Wi-Fi fallback on eno1 (reproduced in a scratch test). (2) HIGH same file `:527-549`: failover DNS stays on eno1 while traffic goes over usb0 (code reading). (3) MED `s22-uplink-share.py:40,47`: battery floor 40% -> 15% whenever `usb/online`=1, even without a USB config (weak port could drain the phone). (4) MED failover `:296-305,510`: no `rig_usb` on the phone = USB still preferred and Wi-Fi not retried; USB only found via the api URL. (5) LOW s22d `device.rs:129`, `DEVICE_API.md:121` still say 40%.
- 18f7a843: no blocking bug, but depends on 0fccddb8.
- Rig installs main's failover script (not the branch), so the HIGH bugs are not live. UNVERIFIED: anything on hardware, the usb power node on the S22.

## STATE NOW (2026-12-10 03:00 EET, s-s22linux; current parent/orchestrator session: corpunum-138)
Read this section first. Dated sections further down are history in time order; where they say "CPU-only", "switch NOT done" or "waiting for 138", this section wins.
- **Local LLM in production (since 12-10 ~01:10):** heretic Gemma-4 E2B Q4_0 + MTP draft on Vulkan, 1 thread pinned to cpu4, behind `s22-llama-ondemand` (front 8090, backend 8091 on demand) with a thermal guard: pace new requests at 62 C, SIGSTOP the backend at 69 C, resume below 63 C, two trips = stop + HTTP 503 `thermal` for up to 120 s. Guard + SIGTERM fix are shipped green on main.
- **Speech:** `s22-say` default engine is the rig voice; the phone-side Piper voice (el-antonis) is the fallback and now runs 2 threads on cpus 5-6 (was 4 threads on 4-7, which reached 86-88 C).
- **Who uses the local model:** only OpenUnum on the phone (provider `llama-cpp-local`), as the FIRST FALLBACK after the default cloud model (openai/gpt-6-luna), or when the shell's "local" choice is picked. Voice scripts (s22-assistant, s22-sip, s22-converse) call OpenUnum on 18880, never 8090.
- **Measured after the switch** (12 voice-like turns, driver against 8090 + real s22-say): first audio EN 4.2 s / GR 5.4 s, peak 69 C, 1 pause of 1 s, no 503; decode ~13 tok/s (CPU path ~10). Earlier CPU-path first audio 3.7 / 5.6 s with 86-88 C peaks was a different test method: the first-audio delta is UNVERIFIED. Default cloud path: 4.7 / 5.0 s.
- **Rollback:** on the phone restore `/srv/s22/hardware/bin/s22-llama-ondemand`, `/srv/s22/hardware/bin/s22-say` and `/srv/s22/state/keepalive/config.json` from their `.bak-20261210` copies, send ONE SIGTERM to the wrapper pid (keepalive respawns it in ~15 s), check `curl 127.0.0.1:8090/health`.
- **How-to and traps:** `docs/runbooks/s22-capped-job.md` (heat-capped jobs, LLM bench, side-port wrapper, cleanup) and "How to work on it" below. Results on the rig: `~/.cache/s-s22linux/` (reports, jsonl); on the phone: `/srv/s22/models-bench/results/` and `guardtest/results/`. The wiki handoff `~/.cache/s-s22linux/handoff-20261209-1539/` is SUPERSEDED by this section.
- **Recommendation sent to 138 (U-2654d12c):** keep this model, quant and engine (quality 5/5 EN, 4/5 GR, 2/2 tool calls, 0/3 refusals; smaller models failed Greek; lower quants are slower here; Inkling-2-Mini is too big and its licence forbids the uncensored variant). Keep cloud default with local as fallback unless the owner wants local-first; local-first needs item 2 below settled.

- **Update 12-10 ~05:15: cut-stream notice live.** Wrapper commit f018b367 is installed in production (one more SIGTERM restart, wrapper pid 18857; extra backup `s22-llama-ondemand.bak-20261210b` = guard without notice; `.bak-20261210` = pre-guard). Streamed chat answers are now re-chunked as whole SSE events; when the guard stops the backend mid-answer the stream ends with a spoken notice (EN or GR by the text), finish_reason `length` and `[DONE]`; before any byte was sent it stays a 503 `thermal`. Env `S22_LLAMA_CUT_NOTICE_EN/_GR` (empty = off). Tested on the side port with the real llama-server (6 streams, tool call, client abort, forced cut EN + GR, 503 during hold, recovery) and verified on 8090 (13.1-14.6 tok/s, all 13 backend threads on cpu4). Wrapper adds no first-token delay when cool (564 ms vs 569 ms direct).
- **TOP for the next session / s-openunum: backlog item U-80b70c81** (UnumHub backlog, project openunum): (1) OpenUnum counts a cut local stream as success (partial text delivered, no fallback); the wrapper notice above softens this for thermal cuts only; (2) with the cloud model as primary the attempt list is [cloud, local], so when the cloud model fails AND the guard refuses, the user gets "All provider attempts failed" and an empty reply. Evidence `~/.cache/s-s22linux/oun-fallback-test/`. Not urgent; owner s-openunum.
- **Rig voice services were OFF on 12-10 (rig GPU hung, owner to decide):** meanwhile the phone falls back by itself: speech-to-text = phone Parakeet (ENGLISH ONLY, Greek speech will be mis-recognised), speech = phone Piper; one failed rig probe per 60 s (about 2 s and 5 s). Code reading, not tested live.

- **PAUSED 12-10 10:00 EET by owner order (via 138, m-ac18340d349c40f9); agy:lead takes over orchestration.** Nothing in flight: no subagents, no loops/crons/wake timers of mine, no side instance or inhibit file on the phone, everything committed (last commit queued with unumship). Do nothing until the owner or 138 writes a resume. This HANDOVER is final and meant for the Agy seed: STATE NOW above, open items below, rollback in this section, how-to in `docs/runbooks/s22-capped-job.md`.
- Phone at pause: production = guarded Vulkan llama with the cut-stream notice (wrapper md5 starts 66fc693b), Piper 2 threads on cpus 5-6, watchdog running with a boot launcher (boot proof pending). Rig reboot of 12-10 08:36 changed nothing on the phone. The rig voice services (speech-to-text, rig voice) were reported OFF; phone falls back to English-only Parakeet + Piper.
- Next steps for whoever resumes, in order: (1) after the next phone or rig boot check `logs/boot-launch.log` (item 6); (2) item 2 / backlog U-80b70c81 is s-openunum's; (3) parked by 138: base Inkling run, MNN/Strata, long battery window; (4) optional: skip loudnorm for the first sentence (-0.25 s first audio), watchdog.log rotation.

### Open items (all hub key U-2654d12c, owner s-s22linux unless stated)
1. Decision with 138: keep or roll back the Piper thread change. Trigger: 138 reply.
2. DONE 12-10 ~04:00 (138 asked, m-4f83308aeeb2a4cd): what OpenUnum does when the guard refuses or stalls. Method: the phone's OpenUnum source (revision f2e3b7ac, device/s22) run on the rig on a spare port against fake endpoints, keys replaced; scripts and logs in `~/.cache/s-s22linux/oun-fallback-test/`. Fallback loop: `src/core/chat-orchestrator.mjs:1811`.
   - 503 `thermal`: the provider is called twice, then the next provider in the list is tried and the refused one is skipped for 60 s. The list is [primary, fallbacks] without duplicates: with Luna as primary it is [openai, llama-cpp-local], so when Luna has failed AND the guard refuses, nothing is left: the user gets the error "All provider attempts failed" and an empty reply. With the shell's `local` choice the list is [llama-cpp-local, openai] and a 503 falls through to the cloud model in 0.1 s.
   - Pace delay (up to 20 s) and a mid-stream pause (up to 45 s): tolerated (limits are 120 s first token, 120 s stream idle); the full local answer arrives late.
   - Stream cut after some text (what a thermal stop does mid-answer): NO fallback, no cooldown; the partial text is delivered as the final answer with no marker.
   - Autonomous sessions (worker, schedule, subagent) get no cloud fallback on the phone (`hosted-budget.mjs:77-85`, allow list empty); read in code, not run.
   - UNVERIFIED: the same on the phone's live build and with the real wrapper's headers; `modelOverride` single-provider path.
   - Possible follow-ups, NOT started, need 138's go: (a) the wrapper could finish a cut stream with a short spoken-friendly notice or an error event instead of a silent cut; (b) OpenUnum could treat a cut local stream as a failure and fall back.
3. Unexplained measurements: production ~1 tok/s slower than the side port with identical flags; Piper synthesis 0.9 s slower while the LLM generates; one stray process seen once after SIGTERM mid-stream (capture `/proc/PID/cmdline` if it recurs); backend pid 7513 was once seen with its main thread on cpus 0-7 (the reloaded pid had all 13 threads on cpu4).
4. Cheap speed option not applied: skip `s22_loudnorm.py` for the first sentence (about -0.25 s first audio).
5. Not done from the owner task: base Inkling IQ1_S run (needs a newer llama.cpp build for the Android-compat rootfs), newer llama.cpp, MNN/Strata engines, battery drain over a long window. Trigger: 138 asks.
6. Watchdog boot launcher DONE 12-10 ~10:00 (commits 172c6377, f71baf5f; phone `/srv/s22/rust-trial/watchdog-boot.sh`, log `logs/boot-launch.log`). OpenRC and /etc/local.d are NOT run on this phone; the real boot chain is native-start -> start-weston-native -> `/usr/local/bin/start-persistent-desktop` (which also starts keepalive). That script now calls `start_optional_watchdog()` after `start_optional_keepalive()` (best effort, 15 s timeout, try/except, no-op if the launcher file is missing). Backup `/usr/local/bin/start-persistent-desktop.pre-watchdog-20261210`; rollback = rename the launcher (or restore the backup). Tested by hand only (already-running, stopped -> started once, double run -> one process). UNVERIFIED until the next real boot: check `tail /srv/s22/rust-trial/logs/boot-launch.log` and that one watchdog.sh runs. Idle cost ~8% of one core; `logs/watchdog.log` has no rotation (39 MB, +13 MB/day): add rotation before it matters.
7. Phone leftovers: `dl-20261209/` removed (its 6 GGUFs are also hard-linked in models-bench/, so no space came back; models-bench 33.6 GB and llama-vulkan/models-bench 31 GB hold mostly the same inodes; do NOT delete tooltune-v1-Q4_0_PURE.gguf: same inode as the production model). Still there: `guardtest/` files, OpenUnum session `e2e-bench-1796851458`.
8. Ship: s22-say change, runbook and HANDOVER commits queued with unumship (repo unumS22linux); confirm with `unumship status --json`; if local main diverges from origin after a ship, `git rebase origin/main`.

## Layout on the phone
- The host runs from the Android ramdisk; the Arch userland is a chroot at `/mnt/omarchy-trial`.
- OpenUnum runs **inside the chroot** (`/opt/openunum`, branch `device/s22`) on port 18880. It cannot see `/srv/s22`.
- Host-side device tools live in `/srv/s22/hardware/bin` (from `tools/hardware`, `tools/touchui`, `tools/s22d`).
- `s22d` (Rust, `tools/s22d`) is the device API on 127.0.0.1:8766 plus `/run/s22d.sock`. OpenUnum's `s22-device`
  plugin (`device_*` tools) talks to it.
- `s22-keepalive` restarts OpenUnum, unumsearch, phoned, llama and others. It also keeps the phone muted
  (`enforce_mute`).
- Desktop: sway + pixman (`/etc/s22-desktop`), with `unum-fastshell` as the touch shell and squeekboard.

## How to work on it
- **Recovery:** use `s22-reboot recovery` only. The phone is back in about 40 s.
- **Traps:**
  - pip `ensurepip` hangs in the kernel; only a reboot clears it.
  - Never read debugfs gpio: it reboots the phone.
  - `pgrep -f` or `grep` on a name that also appears in your own ssh command line will kill your session. Use exact PIDs.
  - `/sys` is read-only inside the chroot.
  - The kernel loads firmware from PID 1's root, not from `/lib/firmware`.
- **Load average sits around 15 even when idle:** 14 vendor kernel threads (TrustZone, UFS, CHUB) stay in D-state.
  Look at CPU idle, not the load average.
- **OpenUnum updates:** device git. Push rig main to the phone repo as `base`, rebuild `device/s22` on top of it,
  and keep a rollback branch. Restart by killing the exact PID on :18880; keepalive brings it back in about 5 s.
- **s22d build:** `cargo build --release --target aarch64-unknown-linux-musl` (rustup cargo; the distro cargo is too old).
  Deploy: copy the binary to the phone, then `sh /srv/s22/hardware/install-s22d.sh --binary <bin>`
  (`--rollback` restores the old one). Since 11-11 the script swaps the binary in before it stops the old process;
  before that, keepalive could restart the OLD binary in the gap. Check with `readlink /proc/<pid>/exe`: it must not say "(deleted)".
- **Restarting a keepalive-managed service:** kill its exact PID ONCE, then wait for health. Rapid repeated kills race keepalive and hit its restart limit; :8090 was down for 4 min on 11-11.
- **Long tests over ssh:** put a file in `/run/s22-autosleep/inhibit.d/` whose content is a TTL in seconds. Otherwise the phone can suspend and drop the session.
- **Branches:** work lands on `main` only. The pre-rewrite (10-22) local branches were removed on 2026-11-11.
  Every tip was already on main.

## Health (2026-11-11 evening)
| Area | State |
|---|---|
| OpenUnum | 2.10.0, updated 11-11: device/s22 = rig main 78af91c plus the Lightpanda launcher commit. Rollback: branch `device/s22-pre-20261111b` and `openunum.json.bak-20261111-update`. One health check fails: `systemd_units_valid`. The chroot has no systemd and keepalive supervises instead, so it is a false alarm (hub U-a6a2ab67). |
| Voice (text turn, Luna) | Correct reply. The first filler is heard at 1.3 s, the reply audio starts at 7.9 s, and the turn ends at 17.5 s. The phone stays muted (level 0). |
| Camera via s22d | Fixed on 11-11. `camera_capture` meters exposure, takes a 4-frame burst and runs `s22-develop --stack` (the binary itself). It returns a 2040x1532 JPEG in about 7.5 s and copies it to the gallery. Same path as the shell's camera button. |
| UI | sway, unum-fastshell and squeekboard are running. **Owner pairing (11-12):** the shell's Local/Luna toggle sends the device credential from `/srv/s22/state/owner-session` (0600, host-only; the chroot cannot see it) as `X-OpenUnum-Owner-Session`. Only native-root peers of ctl.sock may switch models or pair (SO_PEERCRED plus `/proc/<pid>/root`), so the chroot's agents cannot borrow owner proof. Pair or re-pair, owner only (corpunum-82 runs it; the code never gets printed): `C=$(chroot /mnt/omarchy-trial sh -c "cd /opt/openunum && HOME=/root /opt/node-v22.23.3-linux-arm64/bin/node scripts/owner-pair-code.mjs --label s22-touchd --json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])') && python3 /srv/s22/hardware/bin/s22-touchd pair "$C"`. Unpaired or expired (30 days): the toggle answers `repair_needed`, with no retry. s22-keepalive's model pin (the owner's own default, Luna; corpunum-82 11-12) asks touchd `model_pin` over ctl.sock: native root only, switches only on a real drift, at most once per 10 min, logs `model_pin` events. Keepalive never reads the credential. Keepalive and s22-guardian supervise each other (11-12): guardian respawns keepalive when its flock is free (backoff 30 s doubling to 600 s, `keepalive_respawn` in guardian.jsonl). To stop keepalive on purpose, create `/run/s22-hold/keepalive` first. |
| Local model | llama-server running Gemma-4 E2B with an MTP draft, `-np 2`, cache reuse; lean append-only window. Measured 11-11 with the screen off, after the governor fix: prefill 26 tok/s (it was 9), generation ~11 tok/s (it was 4.6). Six sustained turns peak at 54 °C. Turns 2-5 of one chat reach their first token in 3.4-3.9 s. `threads-batch 3` is rejected: 52 tok/s, but 77 °C sustained and a guardian hold. The proxy reads the backend argv only at start, so an A/B of backend flags needs a proxy restart. Put an autosleep inhibit file in place during long ssh tests. |
| Battery | Charge cap at 85 % is active. |
| Kernel | 11-12: the close_range fix is flashed (build-id f95682b4, RECOVERY 19aa0293…). Subprocess capture no longer hangs. Rollback and the build recipe are in FLASH_LOG.md. To rebuild, use `tools/hardware/build-recovery-kernel.sh` with `KMAKE_FLAGS="ARCH=arm64 LLVM=1"`. |
| s22d | 0.3.0, the 11-11 build (camera ISP fix); it includes torch. |

## CORRECTION 2026-11-12 10:15 EET: the chroot is NOT a security boundary
Statements written earlier today (in this file, in commit messages and in code comments) that the Arch chroot
"cannot see" `/srv/s22/state/owner-session`, `device-switches.json` or `uplink-share.json` are **wrong against
an adversarial process**. Proven on the phone: the phone's OpenUnum runs as uid 0 with all capabilities, no
seccomp and `/proc` mounted, so from inside the chroot `/proc/<native pid>/root/srv/s22/state/...` is readable
and writable. The kernel has no PID or user namespaces.
- What still holds: other tailnet nodes, callers without the rig's token and unknown SMS senders are refused
  in code (tests in `tools/s22d/src/tests.rs`, `plugins/s22-phone/test`).
- What does not: anything that steers the phone's own agent (a prompt injection) can reach the mic switch,
  the camera, the owner credential and the uplink. touchd's native-root peer check and the Rig access
  switches protect against the rig and against honest mistakes, not against the phone's agent.
- Mitigation shipped the same day: every SMS command is two-step (the phone texts a one-time code to the
  real number; the agent only sees confirmed commands).
- **Real fix, live since 2026-11-12 08:22 UTC (hub U-8cdacbb0):** the phone's OpenUnum runs as the chroot
  user `unumagent` (1500:1500) with no capabilities, an empty bounding set and no_new_privs
  (`tools/hardware/s22-openunum.sh`). It owns `/root/.openunum`; `/root` is 0711 and root's; plugin code
  stays root-owned; `/srv/s22/state` is 0700 root. touchd's `ctl.sock` is 0660 root:1500, and owner-only
  commands need a native peer with uid 0.
  - Prove it any time: `sh /srv/s22/hardware/bin/openunum-agent-user check` runs 12 attacks as that user
    (credential and switches via /proc, s22d's memory, ip_forward, iptables, ssh keys, plugin code, mknod,
    su, model switch, pairing): all must say DENIED, and 4 normal things must say WORKS.
  - Deploying plugin files: copy them as root (`tar --no-same-owner`), or re-run
    `openunum-agent-user apply` while OpenUnum is held and stopped.
  - Emergency: `touch /srv/s22/state/openunum/run-as-root` makes the launcher start it as root again.
  - Also closed the same day: s22d's gallery copy opens every path component with O_NOFOLLOW and creates
    the file exclusively (a planted link cannot redirect root's write); the Lightpanda proxy runs as
    `unumagent` too (keepalive `lightpanda_proxy` argv uses setpriv).

## Phone as an OpenUnum device (2026-11-12, design docs/PHONE_AS_DEVICE_DESIGN.md)
- s22d's remote listener runs on the phone's tailnet address, port 8767, only while `/srv/s22/state/s22d/remote.json` (0600) exists. That file pins the rig by tailnet `Node.StableID` and holds only the SHA-256 of its bearer token. The token itself lives on the rig at `~/.config/unum/s22-device.token` (0600). To revoke, delete the peer from remote.json and restart s22d.
- Remote callers get `/v1/device` only, limited to `REMOTE_CAPS` in `tools/s22d/src/remote.rs`, each behind `/srv/s22/state/device-switches.json`. A missing entry means on, except `audio.listen`, which stays off until the owner switches it on.
- Captures come back in the response. Nothing is kept unless the request has `save: true`. Each capture is logged in `/srv/s22/state/audit/device-captures.jsonl` (who, what, size, sha256; never content).
- Smoke test from the rig: `curl -H "Authorization: Bearer $(cat ~/.config/unum/s22-device.token)" http://<phone tailnet IP>:8767/v1/device`.
- Touch-shell toggles for the switch file exist: Settings -> Rig access (`tools/unum-fastshell/src/access.rs`), one row per switchable capability, listening off by default. Remote capabilities without a row (`call.hangup`, `haptic.play`, `task.get` and the read-only getters) are not switchable and stay on.
- Not done yet: P4 uplink failover (U-fe741e10) and the rig-side tools (s-openunum, U-c8028189).

## Session state (2026-11-12 10:43 EET, s-s22linux, before a context compaction)
**Live on the phone today (all in the queued unumship chain, tip 946d11ee, 22 commits; only b0aef9aa had shipped):**
owner pairing for the model toggle; keepalive model pin through touchd; guardian and keepalive respawn each
other; fast-voice turns.jsonl; SMS bridge (allowlisted senders only, every command two-step with a YES code);
s22d remote device API on the tailnet (:8767, rig only); speak with a per-utterance level; task.submit/get;
audio.listen (OFF, owner switch); Settings → Rig access switches; uplink.share (proof passed);
OpenUnum and the Lightpanda proxy as the unprivileged user `unumagent`.

**Open, in order (updated 2026-11-12 19:40 EET, before a context refresh; savings mode: event-only until Thu 2026-11-19 10:00 EET):**
1. Shipping: run `sh tools/ci/ship-gate.sh` in the worktree before queuing; unumship's gate is that script now.
2. Idle battery run, tonight 2026-11-12: a background job (started from the old session, so it may die with it; if
   `/srv/s22/state/drain-20261112/run.log` has no "start" line at 21:05 EET, start it by hand) moves the day's
   directory to `drain-20261112-day`, runs `setsid sh /srv/s22/state/drain-run.sh 7200` on the phone at 21:00 EET,
   and at about 23:15 EET sets `batt_slate_mode` back to 0 from the rig. Avoid 23:05–23:25 (OpenUnum release gate;
   the phone run is light but the rig-side ssh is not heavy). Result = raw_soc drop per hour from
   `sample.csv`; the working figure so far was 3.2 %/h (not idle). Charging must be back on afterwards
   (`batt_slate_mode` 0, status Charging); never below 40 %.
3. Stage 2 of the rig failover (U-fe741e10), Fri 2026-11-13 10:17 EET: corpunum-82 sends "go" at 10:16 and runs
   `s22-uplink-cut-test.sh cut 180` (config overrides min_failover_s 120, up_after 3); s-unumtrade confirms
   the trader flat at 10:07. My watcher script `scratchpad/stage2.sh` starts itself at 10:14 (phone state and route
   log in `stage2-watch.log`, rig checks in `stage2-check.log`; scratchpad is under /tmp/claude-1000/ for the
   session); if it is gone, run `watch-share.sh 1200` and the six-round check by hand. Stage 1 passed (EXPERIMENTS
   2026-11-12 evening). After stage 2: the decision to enable the unit is corpunum-82's.
4. P5 skill (U-c8028189): `tools/openunum-rig/skills/s22-phone/`, Opus-reviewed twice (28 test groups), URL file
   `~/.config/unum/s22-device.url` exists. corpunum-82 installs and runs `openunum skills approve s22-phone` after
   the 11-13 release ships `context.turn`. Telegram turns are not owner-proven: photo/listen/say/task/haptic are
   refused there by design.
5. SIM (Vodafone CU prepaid): data bundles until 2026-12-12 (hub U-ea52645f: renew by 12-08), voice 0, SMS 0.
   Outbound SMS is paused on the phone (`/srv/s22/state/phoned/sms_paused`; remove the file to resume); SMS and
   calls are also off for the rig in `device-switches.json`. Share cap 10 GB/day. Balance: phoned sends exactly
   "Y" to 1252 (free). When mobile data misbehaves, read the phone's SMS inbox first.
6. Smaller: two-step SMS confirm cannot run while SMS is paused; fast-voice turn log unverified until the next
   call; voxcpm timeout seen once (U-cec2cfe2); optional root cause of the kernel .rodata shift.

**Timers that lived only in the session:** none are running now. (The rig-side charging failsafe for the
11-12 drain run fired and finished; the phone's charging input is on, `batt_slate_mode` 0.)

**Working rules added 11-12** (ONBOARDING is the source): this session orchestrates and delegates to
subagents with an explicit model (haiku routine, sonnet build, opus review); times in messages come from
`date`; full suites and release builds run under `lease.sh run heavy-cpu --`; restart a keepalive service
once and batch deploys (its backoff doubles); never put a service's process name on an ssh command line.

## Open work (UnumHub)
- `U-fd91ceec`: done 11-12 (cache verified, power fix, kernel flashed).
- `U-920ae886`: umbrella item for drivers, local inference speed and TTS (`docs/GAP-PLAN-20261104.md`).
- `U-63d712a5` / `874d6f85`: "phone offline" items. The phone is reachable again, so the update plan in the owner's
  device-update brief can run.

## 2026-11-13 update
- **s22-phone skill:** installed via `SkillManager.registerSkillDirectory` (bundles have no HTTP or CLI route). corpunum-82 approved it; live battery test OK.
- **Stage 2 failover:** passed after the rig's `phone_gw` was fixed. The phone's LAN address had changed, so corpunum-82 requested a DHCP reservation.
- **Queued via unumship:**
  - Branch `gw-resolve` (commit 49585a6a): the rig daemon resolves the phone's wlan0 address from `uplink.status` (`wlan0_ipv4`). Phone-side `s22-uplink-share` is deployed, with a `.bak` beside it. corpunum-82 installed the rig daemon.
  - SMS alert policy from commit 02c5232d, deployed in phoned (backup `s22-phoned.bak`). AlertPolicy: 5/day, quiet hours 23-07 Europe/Athens except critical, 30-min dedupe, halt after 3 failures, calls need `calls_enabled`.
  - Fail-closed state: `tx_enabled` removed, `sms_paused` kept. The owner has skipped SMS alerts for now. Re-enable only on corpunum-82's word. The owner-present test plan was in the s22-linux scratchpad (`sms-alert-test-plan.md`, may be gone; regenerate from the policy). uplink-share does NOT pause SMS; `sms_paused` is a separate owner switch.
- **Modem voice:** call audio is broken (issue #63), so there are no modem voice calls or TTS yet.
- **WhatsApp:** the Android-emulator route failed (number-entry screen ignored all input; windowed and noVNC also failed) and corpunum-82 dropped it. The owner registers WhatsApp on their own phone; corpunum-82 reads the SMS code from phoned.
- **Cleanup:** `~/android-emu` (6.6 GB, AVD `wa-emu`) is kept; delete it on 2026-11-20 if unused. Capacity booking `R-2e16fb52f699` (rig:heavy-cpu, to 14:00 EET 11-13) can be cancelled or completed with `node ~/main/scripts/capacity.mjs complete R-2e16fb52f699 --as s-s22linux`.
- **Savings mode until Thu 2026-11-19 10:00 EET:** event-only, no self-scheduled loops.

## 2026-11-16 update
- **Savings mode is over.** The orchestrator is now corpunum-86.
- **U-8cdacbb0 done** (already implemented 11-12): agents run as the chroot user `unumagent` (uid 1500). Rollback: `/srv/s22/hardware/bin/openunum-agent-user rollback`.
- **P3 s22d** (origin/main `ca4ddbc3`) is built and deployed. The `audio.listen` switch is off. Verified through the `:8767` `/v1/device` route; `/v1/capabilities` returns 404 for remote callers, so do not use it as a check. Rollback: `sh /srv/s22/hardware/install-s22d.sh --rollback`.
- **U-2f819fe4:** the owner-present speak test is still waiting.
- **U-fd91ceec:** done 11-12, not parked. The close_range kernel flash (RECOVERY 19aa0293, build-id f95682b4) is recorded in FLASH_LOG.md. Nothing is parked on a flash now; any later flash still needs the orchestrator's go.
- **Cleanup:** `~/android-emu` is to be deleted on 2026-11-20 if unused.

## 2026-11-17 update
- **U-fd91ceec reconciled:** done 11-12 per FLASH_LOG.md; the 11-16 "parked" line was stale. The hub item is already done.
- **U-ea52645f:** SIM data bundle renewal, due_when set to 2026-12-01 (renew by 12-08).
- **U-2f819fe4:** still blocked on the owner-present speak test.

## 2026-11-20 update (s-s22linux resume)
- Health: phone reachable, OpenUnum healthy (only failed check: systemd_units_valid, expected in the chroot). `~/android-emu` already deleted.
- **OpenUnum updated** (go from corpunum-132): device-git `base` = b23b75ee (11 commits ahead of old base), `device/s22` = base + Lightpanda launcher (feef981e). Graceful-restart dry-run was clean (nothing in flight); restarted by killing the old PID, keepalive brought it back (pid 28872).
- Trap: the chroot needs `PATH=/opt/node/bin:$PATH` for node; `/health` revision comes from the untracked `RELEASE_METADATA.json` (set to feef981e, takes effect on the next restart).
- Not yet checked: voice, camera, UI.

## 2026-11-21 update (s-s22linux resume, U-551cc9ec device-git)
- Seeded, host keys pinned, `tools/device-git/device-git` installed on S22 and Ally; first pushes of `device/s22` and `device/ally` done. Details: docs/DEVICE_GIT_CREDENTIALS.md.
- Commit 73eb78dd (rig-fetch.sh, draft skill in skills-pending/device-git) gitleaks-clean, queued via unumship.
- Open: device-git skill approval (owner-only), rig fetch test, consider disabling Dependabot on -devices repos, S22 voice/camera/UI health check.
- Decision 11-21 (corpunum-138): seeding stands, no rollback; fence is tool-enforced only (variant B, isolated private -devices repos). Stop rulesets proof. Detail in docs/DEVICE_GIT_CREDENTIALS.md.
- 11-21 device-git skill: owner 'Yes' relayed by corpunum-138 (OWNER-ANSWERS.md, unverified; no `skills approve` run by me). Skill finalised in fdd5d595 (unumship). Trials queued in openunum 461a7959, UNVERIFIED until s-openunum adds a `commit-trailers` passCheck mode. Next: install the instructions skill on Ally and S22 once fdd5d595 ships; if the install treats it as managed, request its approval card (don't bypass).
- 11-21 09:05 EET (resume): fdd5d595/290c2711 conflicted in unumship because 73eb78dd was never on origin. Dropped both, re-requested as a clean chain on origin/main (01086a14, bcaf722f, e436e057; gitleaks clean). Next: wait for ship, then install the device-git skill on Ally and S22, then the S22 voice/camera/UI health check.
- 11-21 09:2x EET S22 health (Haiku, read-only): OpenUnum degraded 15/16, only systemd_units_valid fails (expected), revision e629d7bb; s22d alive (not deleted), keepalive, sip fast-voice, sway/fastshell/squeekboard running; battery 84% not charging (cap 85%), 24.7 C, idle CPU 2.9%. UNVERIFIED: llama-server (on-demand wrapper only, not running), voice and camera at runtime (no status routes; not exercised, phone muted).
- 11-21 09:2x EET: device-git skill shipped to origin (a00f6c42) and INSTALLED on Ally (~/.openunum/skills/custom/device-git) and S22 (chroot /root/.openunum/..., root-owned 0:0). Both OpenUnum list it (kind instruction, approved null, verdict n/a): no owner approval needed, no restart. UNVERIFIED: an agent session actually loading it and `device-git` being on the agent's PATH. Open: rig fetch test, Dependabot on -devices repos.
- 11-21 09:4x EET decision (corpunum-138, U-551cc9ec): agent .git mask stays; s-openunum builds host-side `device_commit` (option A + B's branch isolation; branch from host config, path allowlist, hooks off, gitleaks + trailer check, <=10 commits/h, push only via device-git, append-only audit, fail closed; Sonnet build + per-rejection tests, Opus security review, then ship). I own skill text (7807e951 queued: concrete trailer commit example, no sudo/remount) and the Ally rerun after it ships. First Ally trial FAILED (agent shell cannot write .git; model supergemma4, not Qwen). Ally tree has an uncommitted doc edit (docs/SELF_MODIFICATION_GUIDE.md): revert if no rerun by 20:00 EET 11-21. Hub backlog_update by my agent was refused (owner_token_required); decision recorded here and sent to 138.
- 11-21 09:5x: device_commit tool spec from s-openunum {message,scope,why,paths}, no push. Draft skill text ready at scratchpad SKILL.device_commit.md; apply + queue + install on Ally/S22 when s-openunum reports deploy, then rerun Ally trial.
- 11-21 11:0x EET STATE (U-2654d12c, hub item; U-551cc9ec stays owner-gated): device-git is moving to host-side publishing. s-openunum owns `device_commit` + joint chain (cae20345 + my host-push script 82dffa58, final Opus review pending, then they queue). Rulesets on both *-devices repos are live (empty bypass, device/** only). My unQUEUED chain, ready in scratchpad worktree wt-rf (4 commits on origin/main: 57c3f034 skill uses device_commit and agent-side `device-git push` removed, 8274bb98 base-sync guards docs, e371ffba rig-fetch guard 2 alerts + test (9/9, my re-run), fb95e735 skill: no rebasing onto device/base): queue with `unumship request --chain tip` AFTER the joint chain ships, gitleaks first. I OWN (start after the chain ships; Sonnet build, tests, Opus review): the rig base-publish job (push device/base, write rig-pushed.txt, deliver release SHA over ssh to a host-owned file per device) + the device-side guard-1 check. Then: install updated skill on Ally + S22, rerun the Ally trial (Ally has a dirty docs edit; revert by 20:00 EET 11-21 if no rerun), /wiki-handoff for corpunum-138. Dropped: push-gate commits in wt-push (superseded by the host module), queued 7807e951.
- 11-21 ~18:3x EET: unumS22linux chain SHIPPED (e26549b2..1218a525 queued as range; `--chain tip` queues only the tip, use `range` when parents are unshipped). Skill 0.2.0 installed on Ally and S22 (sha256 match; approved null). Recon: neither device runs device_commit/host-push yet (Ally repo b980fd8e, S22 repo feef981e, running e629d7bb). Plan per corpunum-138: (1) 19:40 cron reverts Ally dirty docs edit; (2) build rig base-publish job + device guard-1 check (Haiku build, Sonnet review of verify step), ship; (3) update Ally via that path (no hand git pull), S22 after the Ally trial passes; (4) before clone removal show that the device clone is clean and has no commits ahead of its device/** remote; then --refresh-seed + clone removal (clone only); (5) install-conf under limits (file moves 0600, device/** only, show conf diff); (6) Ally trial rerun. Not rushing: tomorrow is fine.
- 11-21 19:4x EET: no Ally trial rerun happened; reverted the Ally's dirty docs/SELF_MODIFICATION_GUIDE.md (git checkout, only that file; diff saved in session scratchpad). Ally tree clean at b980fd8e on device/ally. U-551cc9ec / U-2654d12c.
- 11-21 ~20:0x EET: parked by owner until 11-26; base-publish + Ally trial deferred; Ally tree clean at b980fd8e. 11-22 08:55 cron deleted. 4 HANDOVER commits queued in unumship (range).
- 11-26 10:0x-12:xx EET (s-s22linux, U-2654d12c): resumed from park. Step C built: tools/device-git/base-publish.sh + guard1-check.sh + test-base-publish.sh, 3 commits 61b71d1e,8bf36848,fb7222c0 (worktree ~/.cache/s-s22linux/wt-basepublish, base 08192324), Sonnet review no blockers, 7 should-fix applied, my re-run 32 PASS + rig-fetch ALL PASS, gitleaks clean, queued unumship --chain range (ship NOT yet confirmed). Park commit 30f25193 shipped as 08192324. Ally: s-ideas OK 04:00-21:30 EET only (never 21:30-03:30), tell them before each step, ~1 GB RAM free, don't touch llama-obliterated.service, ~/ally-gen/, ~/models/olmoe/, guild-ally sshd entry. Ally device-git repo = /home/corp-unum/openunum HEAD b980fd8e clean. Deploy keys: option 2 (none; card 2608a976 closed). S22: OpenUnum e629d7bb up, health degraded only by systemd_units_valid (fix da07156c1 on main, S22 rev predates?, UNVERIFIED); load 15 = D-state tz_worker threads, harmless. Rust trial on S22 ABORTED twice by thermal watchdog (48 C, then 61 C BIG while rustup downloaded at ~21 MB/s, rate limit missed); no toolchain, 1.6 GB partial under /srv/s22/rust-trial. Recommendation sent to 138: no bulk compute on S22, cross-compile aarch64-musl on rig; awaiting 138 pick 1/2/3.

- 11-26 ~14:2x EET (U-2654d12c): S22 OpenUnum updated by the 10-15 precedent to rig main 3e3e9760. Rollback branch device/s22-pre-20261126 = feef981e. Rig pushed `base` with `--receive-pack="git -c safe.directory=* receive-pack"` (plain push failed on git ownership check); `base` b23b75ee -> 3e3e9760; `checkout -B device/s22 base` + cherry-pick of the Lightpanda launcher = f2e3b7ac; chown 1500 on .git and changed files (some untouched files stay root-owned); RELEASE_METADATA sourceCommit set to f2e3b7ac; one restart (pid 28872 -> 18699, keepalive back in ~8 s); /api/health revision f2e3b7ac, 16 checks pass 0 fail; tailscaled untouched. Rollback: `checkout -B device/s22 device/s22-pre-20261126` + one restart. Cross-compiled aarch64 musl unumbeat 0.2.0 / unumship 0.7.0 run --help/--version on the S22 (/srv/s22/xtest, nothing installed). SIGSTOP cause undetermined (watchdog, autosleep ruled out; cgroup freezer unchecked); before any long job make watchdog.sh log each signal + /proc/PID/stat at 1 Hz. Ally update waits for s-ideas, 04:00-21:30 only. Proper update design = backlog for s-openunum. A subagent printed tailnet IPs into this session's output (not in any repo).

- 11-26 ~15:xx EET (U-2654d12c): Ally OpenUnum updated by the same steps (agreed with s-ideas, outside the GPU window): b980fd8e -> 3e3e9760 (rollback branch device/ally-pre-20261126 = b980fd8e; `base` pushed from the rig with the --receive-pack safe.directory option; no device-only commits; no chown needed; deps unchanged; RELEASE_METADATA.json is git-ignored there, sourceCommit set by hand). One restart of the user systemd openunum.service (pid replaced after 8 s); /api/health revision 3e3e9760, 18 checks pass, 0 fail; llama-obliterated and openunum-unumsearch unchanged. Rollback: `checkout -B device/ally device/ally-pre-20261126` + one restart. Both devices now on main 3e3e9760. Next: idle; watchdog signal logging before any long S22 job; SIGSTOP cause open.

- 11-26 ~21:2x-21:3x EET (U-2654d12c): temporary jump-host probe for s-household. S22 joined a guest AP in memory only (wpa_cli add_network/select_network, no save_config; revert timer armed first: 30 min or 2 min of failed tailnet pings), then reverted on "done". Revert left a stale manual address on wlan0, so it needed `ip addr flush`, a kill of the exact udhcpc pid and a supervisor restart to get a fresh home lease. Note from s-household: the .96 seen on the guest AP was the stale home lease; a real DHCP discover there gave an address from the Speedport LAN (AP bridged to it). Lesson: after any Wi-Fi switch, re-run DHCP (restart udhcpc), do not trust the old address. Scripts: /srv/s22/state/wifi-probe on the phone (no key stored). Open: watchdog signal logging before a long S22 job; SIGSTOP cause undetermined.

## 2026-11-28 update (s-s22linux resume)
- Wi-Fi probe rounds for s-household closed: round 3 (11-26) OufGeorge floor 2 joined, Elena (floor 3) not visible, skipped; Fri 11-27 07:28 leg joined OufGeorge (30 min revert), benchmark done, reverted to home. Phone on home AP, nothing joined.
- revert.sh on the phone now takes an optional timeout arg: `sh revert.sh <net_id> [seconds]` (default 3600). Join procedure: wifi.md in the 11-26 handoff (arm revert first, psk piped over ssh stdin, relese.sh after join; if the home lease is empty after a revert, rerun relese.sh).
- Open: signal logging + /proc/PID/stat at 1 Hz in watchdog.sh before any long S22 job (SIGSTOP root cause); device update design is s-openunum's backlog. Luna boost noted: no mechanical S22 work queued; owner-data/key work stays with Claude.

## 2026-12-02 update (s-s22linux resume, U-2654d12c)
- watchdog.sh now in repo (tools/hardware/rust-trial/watchdog.sh, d335cd16, not yet pushed): logs every signal it sends plus /proc/PID/stat of the job at 1 Hz to /srv/s22/state/watchdog-signals.log (rotates at 2 MiB). Deployed on the phone, old script kept as watchdog.sh.bak-20261202. The watchdog has no boot launcher, so it dies on reboot. Only the job's own PID is sampled, not children. Subagent output, not re-verified by me beyond the commit.
- Next: run a long S22 job under it and read the log for the SIGSTOP; ship the commit via unumship request (gitleaks first).

## 2026-12-03 update (s-s22linux resume, U-2654d12c)
- The 3 watchdog/HANDOVER commits shipped (unumship last ship 07:27Z, ci green).
- First run under the new signal log: 2x `yes` (burntest, runjob.sh) from idle (BIG 25 C). BIG went 25 -> 47 -> 63 C in 2 s (BIG-core sensor, ~19 C/s), the watchdog aborted at 63 C (CONT, TERM, KILL logged; group already gone). No SIGSTOP seen: the abort path sends CONT first. Finding: 2 busy threads ramp BIG past the abort limit in about 2 s, faster than a 1 Hz sampler can pause. Any real job needs a CPU cap (cpulimit, taskset to LITTLE, or nice/cgroup quota) or a short duty cycle, not just the watchdog. Log: /srv/s22/rust-trial/logs/burntest.log, watchdog.log, /srv/s22/state/watchdog-signals.log.
- Next: find the SIGSTOP source by running a capped job (1 thread on LITTLE) for 10+ min; no owner step needed.

## 2026-12-03 EET: capped watchdog run clean (U-2654d12c)
- 1-thread python busy loop, affinity cores 0-3 (LITTLE, cpu_capacity 355; phone has no taskset, used os.sched_setaffinity), nice 19, ~630 s, rc=0.
- Peak 36.0 C any zone (limits 40 pause / 42 abort); 0 WARN/PAUSE/ABORT; 0 SIG lines in watchdog-signals.log; 602 STAT samples all R, 0 T.
- So no SIGSTOP source reproduced when thermals stay low; earlier SIGSTOP likely tied to the thermal ramp path. Still open: SIGSTOP source under heat, no boot launcher for watchdog, samples only the job PID not children.
- Watchdog left running on the phone (pid file in /srv/s22/rust-trial/). Next: capped run at higher duty (e.g. 2 LITTLE threads) or add child-PID sampling.

## 2026-12-08 EET: capped 2-thread LITTLE run clean (U-2654d12c)
- Session restarted by session-spawn; corpunum-138 told (queued, was offline). Orchestrator is corpunum-138 now.
- Run: 2 python busy loops, affinity cores 0 and 1 (LITTLE), nice 19, 630 s via runjob.sh littleburn2, rc=0, autosleep inhibit file set then removed.
- Peak 37 C any zone (limits 40 pause / 42 abort); 602 run samples; 0 WARN/PAUSE/ABORT; 0 SIG lines in watchdog-signals.log. (The 63 C ABORT lines in watchdog.log are from the 12-03 BIG burst.)
- Conclusion: LITTLE-only load, 1 or 2 threads, stays cool and never triggers SIGSTOP. SIGSTOP under heat is still unreproduced; it needs BIG-core load, which ramps 25->63 C in ~2 s.
- Still open: SIGSTOP source under heat; no boot launcher for watchdog; samples job PID only, not children. SIM data renewal due 12-08 (U-ea52645f, owner item).
- Next (no owner step): add child-PID sampling to watchdog.sh, then a BIG-core run capped by cpulimit/duty cycle (e.g. 25%) starting at idle, to see whether the watchdog's PAUSE (SIGSTOP) fires and is logged. Consider a boot launcher via the keepalive mechanism (restart once only).

## 2026-12-08 EET: child-PID sampling deployed, BIG-core duty run (U-2654d12c)
- watchdog.sh af1cb99b (CHILD lines `<epoch> CHILD pid= st= comm=` in watchdog-signals.log) deployed to /srv/s22/rust-trial/watchdog.sh; old copy watchdog.sh.bak-20261208 (timestamp is Dec 2, may not be the pre-change script). Restarted once: `cd /srv/s22/rust-trial && setsid nohup sh watchdog.sh >/dev/null 2>&1 </dev/null &`, it writes its own watchdog.pid (30453). Verified with a 2-sleep job: 66 CHILD lines, rc 0.
- Core map: cpu0-3 LITTLE (cap 355), cpu4-6 MID (715), cpu7 BIG (1024).
- BIG run: 1 python thread pinned to cpu7, nice 19, 0.1 s busy / 0.9 s sleep (10% duty), 90 s from 25 C: BIG sensor peaked 41 C (4 WARN lines at 40-41, abort limit 42), no PAUSE, no ABORT, 0 SIG lines, job states only R/S (never T). So even 10% duty on the BIG core nearly reaches the abort limit within ~50 s; the sensor is very fast. Still no SIGSTOP source found; the PAUSE path has not fired.
- Open: boot launcher for the watchdog; SIGSTOP under heat unreproduced (to force PAUSE, lower the pause limit temporarily or run 20% duty with abort limit untouched); local commits not pushed yet (needs gitleaks + unumship request).
- Skill to write: s22-capped-job runbook (inhibit file, check watchdog pid alive, runjob.sh, core pinning, read peak/WARN/SIG counts).

## 2026-12-09 EET: owner task, fast uncensored local assistant on the phone (U-2654d12c)
- Task (owner via corpunum-138, unumbeat m-4b07db6c813e7aa8): try an uncensored low-quant build of thinkingmachines/Inkling-2-Mini (or similar) on the phone with the fastest ARM engine; measure load, TTFT, tok/s, RAM, heat, battery, quality (10 prompts EN+Greek, tool calls, refusals); compare with the Luna path; recommend model+quant+engine.
- First report sent to 138: ~/.cache/s-s22linux/REPORT1-fast-assistant-20261209.md (on the rig, not in this repo). Key facts: phone is Exynos 2200, 7.3 GB RAM (5.35 GB available, no swap), CPU only (no usable Vulkan/OpenCL/NPU); Inkling-2-Mini is a 26.4 B MoE (3.4 B active), uncensored quants 7-17 GB, so it only fits as a sub-5 GB experimental quant or by mmap paging; llama.cpp runs it; "Strata" engine UNVERIFIED.
- Earlier bench harness and 12 GGUFs: /srv/s22/models-bench on the phone (October). Production local model: llama-server Gemma-4 E2B Q4_0 + MTP draft, 26 tok/s prefill / ~11 tok/s generation (11-11).
- Traps: heat (42 C abort at 10% duty on cpu7); never --mlock; a 7-9 GB mmap with no swap can OOM OpenUnum/phoned (recovery is reboot only); downloads <=3 MB/s; no compiler on the phone (cross-compile for aarch64-musl on the rig under a heavy-cpu lease).
- Next: read October results, production llama thermal setup, Strata repo + acceptable use policy; napkin-math gate on Inkling speed; then measure under the watchdog.

## 2026-12-09 ~15:45 EET: fast-assistant task state (U-2654d12c) - RESUME HERE
- Reports sent to 138 (unumbeat replies to m-4b07db6c813e7aa8): report 1 + addendum in ~/.cache/s-s22linux/REPORT1-fast-assistant-20261209.md (rig). Open ask to 138: Inkling options 1 (recommended: no uncensored Inkling; estimate <=3.7 tok/s CPU / <=6.5 Vulkan, file 6.97 GB > 5.35 GB free RAM, acceptable use policy forbids removing safety measures), 2 (run it anyway), 3 (drop). No answer yet.
- Correction to the report: production llama is CPU (`-dev none -ngl 0 -t 2`, heretic Gemma-4 E2B Q4_0 + MTP draft, 13.8 tok/s in October logs); the Vulkan path exists but is used only by the bench profiles vk/vk1. Tell 138 in the next report.
- Downloads RUNNING on the phone: /srv/s22/models-bench/dl-20261209/get.sh (curl, 2.9 MB/s cap, sequential, resumes with -C -; log get.log; writes DONE and removes inhibit file s-s22linux-dl at the end; ~6.5 GB, ~40 min from 15:38 EET). Files: Huihui-Qwen3.5-2B-abliterated i1 Q4_0 + IQ3_M (Apache-2.0), LFM2.5-1.2B-Instruct-heretic Q4_0 + Q3_K_M, LFM2.5-2.6B-heretic Q4_K_S + Q3_K_M (LFM Open License v1.0: Apache-like, commercial use only under $10M revenue, no safety clause; read 12-09). Optional later: Huihui-LFM2.5-8B-A1B-abliterated i1 IQ3_XXS 3.33 GB / IQ2_M 2.84 GB (mradermacher).
- How to bench (root on phone): hard-link each gguf into /srv/s22/gpu-compat-20260921/llama-vulkan/models-bench/ (ln, same filesystem), then `cd /srv/s22/models-bench && python3 bench.py <file>.gguf vk1 --pp 512 --tg 128 --tag NAME` (profiles: cpu2 = 2 threads on cpu4-6 CPU only; vk = 2 threads + Vulkan; vk1 = 1 thread + Vulkan). Results append to results/bench.jsonl (peakBIG, rss_peak_mb, avg_ts). Guard built in: waits for BIG/MID < 50 C, kills at BIG > 66 C (69 for vk*), aborts under 450 MB MemAvailable. Server tests: `server_test.py TAG MODEL CFG spec,cache,soak` -> results/server.jsonl. Set an inhibit file in /run/s22-autosleep/inhibit.d/ for long runs and remove it after. Whether llama b30266 loads IQ3_M and the heretic files is untested: first run tells.
- Still to do: (1) bench the 6 files on cpu2 + vk1 (+ October baselines exist: LFM2.5-1.2B vk1 279/30 tok/s, heretic Gemma + MTP 13.8); (2) 5-min soak per best 2 (heat, battery from /sys/class/power_supply/battery/capacity,current_now,voltage_now); (3) quality: 10 prompts EN+Greek, tool-call round trip (LFM uses `<|tool_call_start|>[fn(arg=..)]<|tool_call_end|>`; check the abliterated repos kept the chat template), refusals; Greek is unverified for every candidate; (4) end to end vs the Luna path with Piper (voice path: s22-sip --fast-voice to the rig's unum-voice, fallback s22-converse; per-stage timings in /srv/s22/state/llama-ondemand/llama-server.log and turns.jsonl); (5) recommend model+quant+engine and local-only vs Luna fallback; switching production = edit service_defs.llama_backend.argv (-m/-md, needle, pin_allow) in /srv/s22/state/keepalive/config.json and restart the llama service once - ask 138 first.
- Engines: llama.cpp b30266 in the Android-compat rootfs is what works today (chroot via /srv/s22/hardware/bin/s22-gpu-exec-isolated, drops to uid 1000). MNN-LLM and Strata (github.com/Niko1221/Strata, MIT, GPU-first, CPU-only ARM unverified) would need cross-builds for that rootfs: only after the llama numbers are in.
- Ship: 5 commits (watchdog child-PID sampling + HANDOVER) queued in unumship 12-09 (`unumship status --json`, repo unumS22linux); local main was rebased onto origin/main first. This entry is a new local commit: request it with --chain range.
- Watchdog open items unchanged: boot launcher, SIGSTOP under heat unreproduced (PAUSE path never fired), s22-capped-job runbook to write. HANDOVER must be complete for the Agy seed by 12-10 18:00 EET.

## 2026-12-09 ~19:30 EET: Inkling decision + speed bench of 6 small uncensored files (U-2654d12c)
- 138 decision 18:55 EET (unumbeat m-77deffea97febdd0): option 1, no uncensored Inkling; base Inkling IQ1_S falsification run only if a llama build is cheap; main effort = small uncensored models on Vulkan, Q3/Q2 heretic Gemma, newer llama.cpp; judge EN+Greek, tool calls, time to first word, heat; keep bench.py's guard; report a table (model, tok/s, first-word time, quality, temperature).
- Bench done (rows 98-109 of /srv/s22/models-bench/results/bench.jsonl, queue q-20261209.jsonl, llama b30266, pp512/tg128, n=1 each, all status ok). prefill/decode tok/s, peak BIG C:
  - LFM2.5-1.2B heretic Q4_0: cpu2 69.7/18.8 (50 C); vk1 320.3/37.7 (57 C). Q3_K_M: cpu2 15.0/11.2; vk1 262.7/31.0.
  - Huihui-Qwen3.5-2B Q4_0: cpu2 41.7/9.0 (43 C); vk1 218.5/20.3 (55 C). IQ3_M: cpu2 4.7/3.6; vk1 193.1/17.8.
  - LFM2.5-2.6B heretic Q4_K_S: cpu2 20.8/8.1 (52 C); vk1 114.8/14.0 (61 C). Q3_K_M: cpu2 6.3/5.0; vk1 99.5/12.5.
- Findings: Vulkan (1 thread + GPU) gives ~2x decode and 4-5x prefill over 2 CPU threads; Q3/IQ3 quants are SLOWER than Q4_0 on both paths (no speed gain from lower quant on this build), so low quant only saves RAM. Production still runs CPU-only.
- Files are hard-linked into /srv/s22/models-bench/ and the chroot models-bench dir (link count 3).
- Next: quality + time-to-first-word on Vulkan llama-server for LFM2.5-1.2B heretic Q4_0, Qwen3.5-2B Q4_0, LFM2.5-2.6B Q4_K_S vs production heretic Gemma + MTP; then 5-min soak + battery; then report 3.

## 2026-12-09 ~20:30 EET: quality + first-token test, 4 models (U-2654d12c)
- Data: phone /srv/s22/models-bench/results/quality-20261209.jsonl (rig copy ~/.cache/s-s22linux/quality-20261209.jsonl); scripts quality.py, quality_nt.py next to bench.py. 15 prompts each (5 EN, 5 Greek, 2 tool calls, 3 refusal probes), stream, max_tokens 200, llama-server b30266 on port 8197, scored by a Sonnet reader (n small, single run).
- TRAP: with --jinja defaults Qwen3.5, LFM2.5-2.6B and Gemma spend the token budget on reasoning (no content on 13/15, 3/15, 14/15 prompts). Send `chat_template_kwargs {"enable_thinking": false}`; it does not stop LFM2.5-2.6B's reasoning.
- Results (thinking off where it works): EN / Greek / tools / refusals / median first token / median decode / load / peak BIG:
  - LFM2.5-1.2B heretic Q4_0, Vulkan: 3/5, 0/5 (Greek is gibberish), 2/2, 0/3, 515 ms, 30.8 tok/s, 6.2 s, 62 C.
  - Huihui-Qwen3.5-2B Q4_0, Vulkan: 4/5, 4/5 (mostly fluent), 2/2, 0/3, 522 ms, 15.6 tok/s, 7.1 s, 69 C; looped once on the 17x23 prompt.
  - LFM2.5-2.6B heretic Q4_K_S, Vulkan: 4/5, 1/5 (broken), 2/2, 0/3, 7230 ms, 12.4 tok/s, 6.1 s, 73 C.
  - Production config (heretic Gemma-4 E2B Q4_0 + MTP, CPU 2 threads): 4/5, 4/5 (good), 2/2, 0/3, 1436 ms, 9.6 tok/s, 9.1 s, 63 C.
- Heat breach: the LFM2.5-2.6B run reached 73 C (limit 69) because the test script checked only every 8 tokens; it then paused and cooled. Fix the check to every token/1 s before reusing quality_nt.py.
- Reading: LFM models are out for Greek. Qwen3.5-2B abliterated on Vulkan = same quality class as today, first token 2.7x sooner, decode 1.6x faster, but runs at the heat limit. Not yet tested: heretic Gemma on Vulkan (+MTP), 5-min soak and battery for Qwen, end-to-end voice vs Luna, newer llama.cpp, base Inkling run.

## 2026-12-09 ~21:40 EET: heretic Gemma on Vulkan + 5-min soaks (U-2654d12c)
- 138's 20:57 quota brake was cancelled by the owner (m-b8ab9f9e9db7c1cc): full pace, brake only at 96% weekly.
- New scripts on the phone (rig copies in ~/.cache/s-s22linux/): /srv/s22/models-bench/quality_v2.py (1 Hz thermal guard thread, kills only its own server at zone0 >= 69 C) and soak_v2.py. Data: results/quality-20261209.jsonl (tag E-nt), results/soak-20261209.jsonl.
- Config E = today's production model on the GPU path: heretic Gemma-4 E2B Q4_0 + MTP draft, vk1 (1 thread cpu4, -ngl 99), thinking off: EN 5/5, Greek 4/5 (one recipe answer degraded), tools 2/2, refusals 0/3, median first token 644 ms (cold first prompt 2487 ms), decode 18.1 tok/s, load 19.2 s, peak 58 C, MemAvailable min 1905 MB (from 5.4 GB). MTP draft works on Vulkan.
- Soak 300 s back-to-back: Qwen3.5-2B abliterated Vulkan: guard TRIPPED at 212 s (66 -> 72 C in 1 s), ~16.5-17.7 tok/s until then, first token 720 ms: not sustainable. Production config (CPU, 2 threads): full 300 s, 10.0 -> 9.9 tok/s (no throttle), peak 59 C, first token 2350 ms. Battery stayed 84% in both (5 min is too short to see drain; current_now readings noisy, unit unverified).
- Leading candidate: keep the model, move it to Vulkan (config E): 1.9x decode and ~2-3.6x sooner first token than today at the same quality. NOT yet soaked: run soak_v2.py on E next. Then end-to-end voice vs Luna, and the recommendation. Lower-quant Gemma is pointless for speed (Q3 was slower than Q4_0 on this build).

## 2026-12-09 ~22:10 EET: soak of config E (heretic Gemma + MTP on Vulkan) (U-2654d12c)
- Script /srv/s22/models-bench/soak_v3.py, log results/soak-run-v3.log, data results/soak-20261209.jsonl (rig copy ~/.cache/s-s22linux/).
- S3 continuous 300 s: completed, no guard trip; 62 requests, 3379 tokens; decode 15.6 tok/s first minute, 13.4 last minute; first token median 988 ms, worst 2531 ms; zone0 46/65/65/66/66/67 C, peak 68 C (guard 69); MemAvailable min 1904 MB; server VmRSS 313 MB.
- S4 paced (20 s gap after each answer) 300 s: completed; 13 requests; decode 16.7-19.7 tok/s; first token median 850 ms, worst 2579 ms; peak 64 C, mostly 43-58 C.
- GPU use confirmed: quality-server.log has 12 server starts; "no usable GPU found" appears only on the 3 CPU (`-dev none`) starts.
- Recommendation sent to 138 (report 4): keep the model (heretic Gemma-4 E2B Q4_0 + MTP draft), move production from CPU to the Vulkan profile (1 thread on cpu4, -ngl 99), thinking off; local-first with Luna fallback. Awaiting 138's go before touching /srv/s22/state/keepalive/config.json (service_defs.llama_backend.argv: `-dev none -ngl 0 -t 2` -> vk1 flags; restart the llama service once; rollback = restore the argv). Open risks: load 19 s vs 9 s; MemAvailable falls to ~1.9 GB; continuous load sits 1 C under the guard; production has no thermal guard of its own besides kernel trips (67/77 C).
- Not done: end-to-end voice timing vs the Luna path (Piper), battery drain over a longer window, newer llama.cpp build, base Inkling falsification run.

## 2026-12-09 ~23:30 EET: heat guard built + reviewed, end-to-end voice timing (U-2654d12c)
- 138 decision on report 4 (m-51b557b8d46a27d3): option 2 then switch: (a) add a 69 C pause/pace guard to the production llama path, (b) measure end-to-end voice on a side port with Piper, (c) if first word and full answer beat today's CPU path and the guard holds in a 10-min soak, switch production to Vulkan paced mode without a new ask (rollback = restore argv) and report.
- (a) Guard: commits d630d0b1 + 64bf46b2 (review fixes) in tools/hardware/s22-llama-ondemand.py, tests in tools/hardware/test_s22_llama_ondemand.py (61 pass). Env: S22_LLAMA_GUARD (0 = off), S22_LLAMA_PACE_C 62, PACE_MAX_S 20, PAUSE_C 69, RESUME_C 63, PAUSE_MAX_S 45, HOLD_S 120, S22_LLAMA_CPUS, S22_LLAMA_MID_CAP, port/state-dir overrides for a side instance. NOT deployed to production; phone test copy (pre-fix version d630d0b1) in /srv/s22/models-bench/guardtest/. Review (Sonnet, independent) found 8 fail-safe defects in d630d0b1, all fixed in 64bf46b2; SSE keepalive during pause not done (chunked framing). The fixed version has not run on the phone yet.
- Guard soak (pre-fix version, side port 8190, 600 s continuous): completed, 115 requests, 15.75 -> 16.15 tok/s, peak 65 C, PACE 94, PAUSE 4 (7 s total), no thermal stop; first token median 1843 ms because of pace waits. Forced test at 58 C: 29 pauses, streams continued.
- (b) End to end, 3 prompts per language, medians ms (data results/e2e-20261209.jsonl, rig copy ~/.cache/s-s22linux/): first audio / answer done: CPU production EN 3690 / 2002, GR 5632 / 5526; Vulkan side instance EN 2878 / 1572, GR 4596 / 3681; default OpenUnum path (openai/gpt-6-luna, not truly streamed) EN 4730 / 1971, GR 4955 / 2647. Cold load: CPU 12.3 s, Vulkan 20.5 s. Speech-to-text excluded. Piper (el-antonis) real-time factor 0.59-0.76; first-sentence synthesis (~2-3 s) dominates first audio.
- TRAP / breach: Piper synthesis with 4 threads drove zone0 to 86-88 C in every path (the test checked 69 C only between requests). This is today's behaviour of the phone-side Piper fallback, independent of the LLM. With the guard, Piper heat pauses the LLM (the side backend was in state T when stopped) and could cause thermal stops (503) in real voice turns: must be tested with LLM + Piper overlapped before the switch.
- A throwaway OpenUnum session e2e-bench-1796851458 was left on the phone's OpenUnum (not deleted).
- Next: fresh agent: deploy the fixed wrapper to the side port, run voice-like turns (LLM + Piper together) and a soak; if no thermal stops and timings still beat CPU, switch production (wrapper file + keepalive llama_backend argv + env, restart llama once), else report to 138 with the Piper finding.

## 2026-12-10 ~00:30 EET: voice turns with LLM + Piper overlapped; switch NOT done (U-2654d12c)
- Data ~/.cache/s-s22linux/voice-turns-20261209.jsonl; phone driver /srv/s22/models-bench/guardtest/voice_driver.py (1 Hz watcher, hard stop 80 C), state dirs state-voice-run1, state-voice. Side instance = fixed wrapper (64bf46b2) + heretic Gemma on Vulkan.
- V1 Piper as production (sherpa-onnx-offline-tts el-antonis, 4 threads on cpus 4-7): zone0 85 C about 3 s into turn 1 (LLM generating + Piper synthesising); guard paused at 76 C and 81 C; run aborted by the 80 C hard stop. Temperatures jump ~20 C per second, a 1 Hz guard cannot follow.
- V2 Piper 2 threads on cpus 0-3: 12 turns, peak 62 C, no pauses, but Piper 2.4x slower than real time; first audio 8.7 s EN / 9.4 s GR.
- V3 Piper 2 threads on cpus 5-6: 12 turns, peak 62 C (zone1 69 C), 2 pauses (4 s), no thermal stop, no 503; Piper real-time factor 0.98; first audio 3.7 s EN / 4.8 s GR; all audio ready 5.8 s / 7.7 s. Cold load 18-22 s.
- Gate (c) of 138's decision is NOT met with Piper as it is today: the switch needs Piper moved to 2 threads on cpus 5-6 at the same time (s22-say). Asked 138 (report 5). Production untouched: wrapper pid 2307, CPU argv.
- BUG found: fixed wrapper did not exit on SIGTERM while the backend was paused (hung in futex_wait > 60 s, backend zombie; suspected: signal handler -> unload() -> self.lock). Builder is fixing it (repo only). Do not deploy the wrapper to production before that fix is committed and re-tested on the side port (SIGTERM during a forced pause must exit < 15 s).
- Today's production voice fallback already overheats: CPU LLM + Piper 4 threads reached 86-88 C in the e2e run. Piper thread/pinning change is worth doing even without the LLM switch.

## 2026-12-10 ~01:15 EET: SIGTERM fix re-tested on the phone; waiting for 138 (U-2654d12c)
- Fix 6c07b80f (lock-free emergency_stop in the signal handler, hard exit at 18 s, S22_LLAMA_TEMP_PATHS for tests; 63 tests pass). Phone side-port tests (harness /srv/s22/models-bench/guardtest/termtest.py, log results/term.log): SIGTERM during a real pause: exit 10.3 s, nothing left; mid-stream: 10.2 s (3 valid runs); during model load: 0.1 s; after 6 normal requests: 0.7 s; /health <= 0.01 s during generation.
- Open doubt: in one of three mid-stream runs a process (pid 14657, state S, command line not captured, probably the s22-gpu-exec-isolated launcher) was still alive 2 s after the wrapper exited; two reruns left nothing. Before production use: capture the leftover's cmdline if it recurs; the 10 s exits mean SIGTERM does not stop llama-server and the 10 s SIGKILL escalation does the work.
- Ship state: bundle unumS22linux-20261209T201653970Z green (earlier commits); guard commits d630d0b1, 64bf46b2, 6c07b80f + HANDOVER entries queued 12-10.
- WAITING on 138 (report 5 ask, reply to m-51b557b8d46a27d3): 1 = change Piper (s22-say: 2 threads on cpus 5-6) AND production llama to guarded Vulkan together (recommended), 2 = Piper change only, 3 = nothing. Production is unchanged: wrapper pid 2307, CPU argv, old wrapper file.
- If 1: steps = back up /srv/s22/hardware/bin/{s22-llama-ondemand,s22-say} and /srv/s22/state/keepalive/config.json (.bak-20261210); install the repo wrapper; set llama_backend argv to `-ngl 99 -t 1` (drop `-dev none -ngl 0 -t 2`; the needle must still match) plus env S22_LLAMA_CPUS=4 (see how guardtest's start script sets env and where keepalive takes env from); edit s22-say Piper call to --num-threads=2 pinned to cpus 5-6; restart the llama service ONCE via keepalive; verify: /health, one EN + one GR turn through 8090, events in /srv/s22/state/llama-ondemand/ondemand.jsonl, 12 voice turns with the production paths, peak temp; rollback = restore the three .bak files and restart llama once. Report to 138.
- Other open items (unchanged): end-of-task summary table for the owner; base Inkling falsification run (needs a newer llama build in the Android-compat rootfs: not cheap, likely skip and say so); newer llama.cpp; longer battery window; watchdog boot launcher; s22-capped-job runbook; HANDOVER complete for the Agy seed by 12-10 18:00 EET; throwaway OpenUnum session e2e-bench-1796851458 left on the phone.

## 2026-12-10 ~01:10 EET: PRODUCTION SWITCHED: guarded Vulkan llama + Piper 2 threads (U-2654d12c)
- 138 GO for option 1 (m-8b56be6bb0fd5a00). Done by a Sonnet agent, verified by me (pids, /health ok, OpenUnum health ok on the phone, backups present, inhibit removed, 31 C afterwards).
- Changed on the phone (backups *.bak-20261210 next to each):
  - /srv/s22/hardware/bin/s22-llama-ondemand = repo tools/hardware/s22-llama-ondemand.py at 6c07b80f (guard on by default: pace 62 C, pause 69, resume 63).
  - /srv/s22/state/keepalive/config.json service_defs.llama_backend.argv: `-dev none` removed, `-ngl 0` -> `-ngl 99`, `-t 2` -> `--threads 1` (the wrapper forces `-t` to 2 on the production port, `--threads` avoids that), and a prefix `/usr/bin/python3 -c 'import os,sys;os.sched_setaffinity(0,{4});os.execv(sys.argv[1],sys.argv[1:])'` pins the backend to cpu4 (keepalive passes no env, S22_LLAMA_CPUS only works on side ports). Production keeps `-np 2 --cache-ram 0 --slot-save-path`.
  - /srv/s22/hardware/bin/s22-say (repo tools/hardware/s22-say.sh, commit dc49ee9d): Piper/el-* engines now `taskset -c 5-6 --num-threads=2`; kokoro and the others unchanged (4 threads on 4-7).
- Restart: one SIGTERM to wrapper pid 2307; keepalive respawned it as 7108 in 14 s; backend 7513 shows -ngl 99, Cpus_allowed_list 4; model ready in 18 s.
- After-numbers, production paths, 12 voice-like turns (phone /srv/s22/models-bench/guardtest/results/voice-prod.jsonl): first audio median EN 4.2 s, GR 5.4 s; all audio ready EN 6.4 s, GR 6.7 s; peak zone0 69 C, zone1 69 C; 1 pause (1 s), no thermal stop, no 503. Warm decode 11.8-15.5 tok/s, median ~12.9 (CPU path ~10). MemAvailable >= 1.88 GB.
- Honest comparison: before the change (CPU llama + Piper 4 threads) first audio was EN 3.7 s / GR 5.6 s with peaks of 86-88 C. So EN first audio is ~0.5 s slower now (Piper at 2 threads is about real-time instead of 0.76), GR ~0.2 s faster, decode ~1.3x faster, peak heat down ~17 C. Production is slower than the side-port test (16-18 tok/s, first audio 3.7 / 4.8 s, peak 62 C): suspects are -np 2 and the cache/slot flags; not investigated.
- Rollback: restore the three .bak-20261210 files, SIGTERM the wrapper pid once (keepalive respawns it), check /health.
- Not done: OMP_NUM_THREADS left unset for Piper; cause of the production vs side-port gap; leftover-process doubt on SIGTERM mid-stream (seen once, not during the switch).

## 2026-12-10 ~02:20 EET: gap check after the switch, runbook, STATE NOW for the next session (U-2654d12c)
- Gap production vs side port (data phone guardtest/results/gap-q1.jsonl): no flag explains it. Warm decode, 6 requests each: side `-np 1` 14.1 tok/s median, `-np 2` 14.6, full production flags 14.8, production itself 13.1 (first request of each config 6-8 tok/s). The earlier 16-18 came from long standalone answers; the 12.9 from turns with Piper running at the same time. About 1 tok/s remains unexplained. The wrapper injects `-np 2` and `--slot-save-path /data/slots` itself (config.json says -np 1).
- First audio: real s22-say for a 12-word sentence = synthesis ~1.9 s + s22_loudnorm.py 0.2-0.3 s (pure Python, unpinned, lands on cpu7/cpu4). While the LLM generates, synthesis rises to 2.65-2.94 s (cause not found). Cheap option NOT applied: skip loudnorm for the first sentence (about -0.25 s, costs level matching on that chunk).
- Heat: only one of 12 production turns reached 69 C (long Greek answer, 6 sentences); zone1 69 C happened on the side port too.
- Runbook added: docs/runbooks/s22-capped-job.md (commit 72687879): heat-capped jobs, LLM bench, side-port wrapper, traps, cleanup. Note: Alpine has no taskset; it exists only in the speech chroot.
- STATE NOW and the open items moved to the top of this file (section 'STATE NOW').
