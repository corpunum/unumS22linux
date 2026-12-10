#!/usr/bin/env python3
"""s22-llama-ondemand: load the :8090 local fallback model only when it is used.

Native (Alpine) root, as root; supervised by s22-keepalive (service "llama").
Listens on 127.0.0.1:8090, where OpenUnum, s22-assistant and s22-touchd expect
the local model (the keepalive "llama_backend" argv; since 2026-10-22 Gemma-4 E2B
on the CPU), and runs the real llama-server on 127.0.0.1:8091.

  * A real request (anything but the probes below) starts llama-server if it
    is not running (warm load measured at ~2.6 s on the phone, against ~35 s of
    prefill for a fallback turn), then the connection is relayed byte for byte
    (streaming works).
  * OpenUnum probes the provider every few seconds (GET /health, /v1/models,
    /props, /slots). While the model is unloaded these are answered from the
    copies cached the last time it was up (/health: {"status":"ok"}), so
    probes never load the model and the fallback still counts as available.
  * After IDLE_S (default 600 s) without requests, llama-server is stopped by
    its exact process group.
  * /run/s22-hold/llama (s22-guardian, thermal) blocks loading: requests get
    503 and a running server is left to the guardian.

  * Prompt precache (2026-10-12). A cold prefill of OpenUnum's ~5.6k-token system prompt + tool
    schemas costs 4-8 min on the phone CPU. The proxy therefore learns the STABLE PREFIX of the
    real chat requests it relays (leading system messages + tools + template knobs), keys it by
    sha256(prefix + model file + KV layout), warms it once in the background (system + tools +
    a one-character user turn, 1 token) and saves the llama-server slot to --slot-save-path.
    After every backend load the slot for the incoming request's prefix (else the current one) is
    restored (~0.14 s) BEFORE the request is relayed, so llama.cpp's prompt cache (--cache-reuse)
    only has to process the new tail. A changed prefix is re-warmed after the request that
    carried it; the last 3 prefixes/slots are kept. The warm job is cancelled if a request for a
    different prefix arrives, honours the guardian hold, and counts as "active" (no idle unload
    while it runs). All of it is best effort: any failure just means a cold prefill, as before.

  * Lean local profile (2026-10-22, default on). The local model is Gemma-4 E2B on two throttled
    A710 cores: ~20-30 tok/s prefill. OpenUnum's controller prompt (~12.5k chars of system text,
    a session digest and a ~3k-char per-turn context block in the user message) costs 3-8 min
    before the first token, and no OpenUnum knob shrinks it with guardrails off. So for chat
    requests the proxy rewrites what the LOCAL model sees (cloud routes never pass here):
    one short byte-stable system prompt (so the prefix slot cache keeps working), the request's
    own tools, the last LEAN_KEEP_MSGS messages with old ones clipped, the digest / turn-context
    / internal-directive blocks stripped from user text, max_tokens capped. OpenUnum's own
    prefix prewarm (POST /completion with n_predict 0) is answered here without loading the
    model, since the lean prompt never uses that prefix. Off: S22_LLAMA_LEAN=0 or the file
    STATE/lean-off (checked per request).

  * Append-only lean history (2026-11-04). The lean window used to slide by one message per turn, so
    everything after the system prompt changed every turn and llama.cpp re-prefilled the history (measured
    cache_n/prompt_n 675/428). LeanWindow now keeps the window start, clips each message once by role,
    and cuts back (MAX 16 -> KEEP 6) in one block; requests carry cache_prompt + n_keep; llama-server runs
    S22_LLAMA_SLOTS (default 2) slots over the same -c so side requests do not evict the chat's KV cache.

  * Hard per-request limits (2026-10-22, issue #75). A stuck local turn once kept the CPU busy for
    ~45 min (900 s first-token cap x retries). Now every relayed generation request has a wall
    clock: a streamed request must produce model output within FIRST_S (150 s), any request ends
    after MAX_S (420 s). Over the limit the proxy answers 504 (or cuts the stream), closes the
    backend connection (llama-server cancels the task), and 3 s later measures the backend's CPU:
    still busy (> 30 % of a core) with no other request -> unloaded by its exact process group.
    Retry budget: the same request (hash of its messages/prompt) aborted RETRY_MAX (2) times
    within RETRY_WINDOW_S (30 min) is refused at once with 503, without loading the model.
    Survives restarts: the budget, the in-flight requests and the backend pid are kept in
    STATE (budget.json, active.json, backend.json). A new proxy kills a backend left by the old
    one (exact pid, checked cmdline) and counts the requests it was serving as failures.
    POST /_s22/abort stops all in-flight requests (s22-turnguard uses it); POST /_s22/unload unloads the
    model now if nothing is in flight (s22-llm-bench); GET /_s22/status.
    Env knobs: S22_LLAMA_FIRST_S, S22_LLAMA_MAX_S, S22_LLAMA_RETRY_MAX, S22_LLAMA_RETRY_WINDOW_S
    (0 disables a limit).

  * Thermal guard (2026-12-09, S22_LLAMA_GUARD=0 disables). The GPU profile (1 thread on cpu4, -ngl 99)
    reaches 68 C BIG under continuous generation; only kernel trips (67/77 C) stood behind it. A 1 Hz
    sampler reads max(thermal_zone0, thermal_zone1). PACE: a new generation request waits (at most
    S22_LLAMA_PACE_MAX_S, 20) while the temp is >= S22_LLAMA_PACE_C (62). PAUSE: with a backend running and
    temp >= S22_LLAMA_PAUSE_C (69) the backend's process group (the pid this proxy started) gets SIGSTOP; SIGCONT
    when temp < S22_LLAMA_RESUME_C (63) or after S22_LLAMA_PAUSE_MAX_S (45). Resumed by timeout and still >= the
    pause limit, twice in a row: the backend is stopped like the idle path does and the in-flight request gets
    503 {"error":{"type":"thermal"}} (a stream already started is cut); new requests get the same 503 until the
    temp is below the pace limit, so the caller falls back to the remote model. SIGCONT always goes first on
    every stop/exit path. Events PACE / PAUSE / RESUME / THERMAL-STOP (with temp) go to ondemand.jsonl.
    Thermal aborts do not charge the retry budget.

Measured 2026-10-10 (sway, idle): unloading frees ~860 MB of MemAvailable and
~0.5-1 % of a core; temperature unchanged (31-32 C).

  s22-llama-ondemand serve [--idle-s N]
  s22-llama-ondemand status
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

LISTEN = ('127.0.0.1', 8090)
BACKEND_PORT = 8091
HOLD = Path('/run/s22-hold/llama')
# While a request or warm job runs, an inhibit file tells s22-autosleep the phone is working: it keeps the
# phone awake AND keeps the cpufreq governor on schedutil. With the screen off, autosleep used to switch to
# powersave, which held the pinned A710 cores at 576 MHz mid-prefill (9 tok/s instead of ~30, 2026-11-11).
# The content is a TTL in seconds, so a crashed proxy cannot keep the phone awake for long.
AUTOSLEEP_INHIBIT = Path('/run/s22-autosleep/inhibit.d/llama-ondemand')
AUTOSLEEP_INHIBIT_TTL_S = 900
STATE = Path('/srv/s22/state/llama-ondemand')
LOCK = Path('/run/s22-llama-ondemand.lock')
KEEPALIVE_CONFIG = Path('/srv/s22/state/keepalive/config.json')
CACHED = ('/health', '/v1/models', '/props', '/slots')
# Cool profile, measured 2026-10-10 (4 back-to-back fallback turns, Qwen3.5-0.8B on the GPU):
#   any core, -t 4, full clocks   BIG 80-82 C in seconds, guardian stops it
#   mid cores 4-6, -t 2, 2.5 GHz  65 C, guardian stops it after 2 turns
#   mid cores 4-6, -t 2, 1.8 GHz  49 C max / 43 C avg over 97 s, gen ~18 tok/s, pp ~77 tok/s
# llama.cpp's CPU threads busy-wait on the GPU; on the X2 core (cpu7) that alone heats BIG.
# So: pin the server to the A710 cores, 2 threads, and cap that cluster only while loaded.
COOL_CPUS = {4, 5, 6}
COOL_THREADS = '2'
# Prefill threads (2026-11-04). llama-server's -tb (--threads-batch) is used for prompt processing only;
# generation stays on COOL_THREADS. Phone bench 2026-10-11 (Gemma-4 E2B Q4_0, cores 4-6): pp512 32 tok/s at
# 2 threads / 1.8 GHz, 55 tok/s at 3 threads / 2.5 GHz (that run was sustained: thermal abort at 68 C).
# A lean-profile turn prefills a few hundred new tokens, a burst of seconds, so a third prefill thread can
# cut the time to first token without the sustained heat. OFF until tools/model-bench/s22-llm-bench.py has
# measured turn TTFT and peak temperature on the phone: S22_LLAMA_THREADS_BATCH=3, or "3" in the file
# STATE/threads-batch (read at every backend load, no restart needed). 1..len(COOL_CPUS): more threads
# than pinned cores would oversubscribe them.
THREADS_BATCH_FILE = 'threads-batch'
MID_MAX_FREQ = Path('/sys/devices/system/cpu/cpu4/cpufreq/scaling_max_freq')
MID_CAP_KHZ = int(os.environ.get('S22_LLAMA_MID_CAP_KHZ', '1800000'))
# -- prompt precache
SLOT_ARG = '/data/slots'            # as seen inside the isolated exec (chroot = the llama-vulkan dir)
KEEP_PREFIXES = 3
MIN_PREFIX_CHARS = 2000             # ignore small prompts (probes, one-off helpers): not worth a slot
WARM_TIMEOUT_S = 1800
CHAT_PATHS = ('/v1/chat/completions', '/chat/completions')
# first streamed chunk that carries model output (text, reasoning or a tool call), i.e. the real time to first token
CONTENT_RE = re.compile(rb'"(?:content|reasoning_content|tool_calls)"\s*:\s*(?:"[^"]|\[)')
WARM_QUIET_S = float(os.environ.get('S22_LLAMA_WARM_QUIET_S', '60'))   # warm only after the conversation went quiet
MAX_PREFIX_FRAC = 0.6
MAX_BODY = 8 * 1024 * 1024
# -- lean local profile
LEAN_DEFAULT = os.environ.get('S22_LLAMA_LEAN', '1') != '0'
LEAN_MAX_MSGS = 16                  # the window grows to this, then is cut back to LEAN_KEEP_MSGS in ONE block
LEAN_KEEP_MSGS = 6                  # non-system messages kept (a tool result keeps its assistant call)
LEAN_CLIP_OLD = 600                 # chars kept of a message before the current user turn
LEAN_CLIP_USER = 1500               # append-only window: a message is clipped once, by role, wherever it sits
LEAN_CLIP_TOOL = 2500               # chars kept of a tool result in the current turn
LEAN_MAX_TOKENS = 768
SLOTS = max(int(os.environ.get('S22_LLAMA_SLOTS', '2') or 2), 1)   # llama-server slots; the -c budget is split between them
LEAN_MIN_SYSTEM = 4000              # a request without tools is only rewritten if it carries a controller-size prompt
WARM_PATHS = ('/completion', '/completions')
DIRECTIVE = '[OPENUNUM INTERNAL TURN DIRECTIVE]'
# -- hard per-request limits (issue #75)
REQ_FIRST_S = float(os.environ.get('S22_LLAMA_FIRST_S', '150'))
REQ_MAX_S = float(os.environ.get('S22_LLAMA_MAX_S', '420'))
RETRY_MAX = int(os.environ.get('S22_LLAMA_RETRY_MAX', '2'))
RETRY_WINDOW_S = float(os.environ.get('S22_LLAMA_RETRY_WINDOW_S', '1800'))
STUCK_CPU_PCT = 30.0
STREAM_RE = re.compile(rb'"stream"\s*:\s*true')
GEN_PATHS = CHAT_PATHS + WARM_PATHS
LEAN_SYSTEM = (
    "You are OpenUnum, the owner's personal assistant, running on the owner's Samsung Galaxy S22 "
    "(native Linux) on a small local model with no cloud access to other models. "
    "Reply briefly and directly, in the language the user writes in; plain text, no long lists unless asked. "
    "Use a tool only when the answer needs fresh, online or device information you do not have; "
    "tool_search finds more tools (phone, files, shell) by description. "
    "Never claim you did something unless a tool result in this conversation shows it. "
    "Current date: {date}.")
DEFAULT_ARGV = ['/usr/bin/python3', '/srv/s22/hardware/bin/s22-gpu-exec-isolated',
                '/srv/s22/gpu-compat-20260921/llama-vulkan', '--bridge-v4', '/system/bin/llama-server',
                '-m', '/models/Qwen3.5-0.8B-Q4_0.gguf', '-ngl', '99', '-t', '4', '-c', '16384', '-np', '1',
                '-fa', 'on', '--cache-ram', '0', '--host', '127.0.0.1', '--port', str(BACKEND_PORT),
                '--reasoning', 'off', '--no-webui']


# -- thermal guard (see module doc)
GUARD_ZONES = ('/sys/class/thermal/thermal_zone0/temp', '/sys/class/thermal/thermal_zone1/temp')


def read_temp_c(zones=None) -> float | None:
    """max over the readable zones in C, or None if none can be read (the guard is then inert).
    S22_LLAMA_TEMP_PATHS (colon separated) replaces the zone files, for tests."""
    if zones is None:
        env = os.environ.get('S22_LLAMA_TEMP_PATHS')
        zones = tuple(p for p in env.split(':') if p) if env else GUARD_ZONES
    best = None
    for z in zones:
        try:
            with open(z) as f:
                v = int(f.read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        best = v if best is None else max(best, v)
    return best


def _env_f(env, name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except (TypeError, ValueError):
        return float(default)


class ThermalGuard:
    """PACE before a generation request, PAUSE/RESUME/THERMAL-STOP of the running backend. All time and
    I/O is injected (temp_fn, clock, sleep, od.signal_group), so tests drive tick() with no threads."""

    def __init__(self, od: 'OnDemand', env=None, temp_fn=read_temp_c, sleep=time.sleep, clock=time.monotonic):
        env = os.environ if env is None else env
        self.od, self.temp_fn, self.sleep, self.clock = od, temp_fn, sleep, clock
        self.enabled = str(env.get('S22_LLAMA_GUARD', '1')).strip() != '0'
        self.pace_c = _env_f(env, 'S22_LLAMA_PACE_C', 62)
        self.pace_max_s = _env_f(env, 'S22_LLAMA_PACE_MAX_S', 20)
        self.pause_c = _env_f(env, 'S22_LLAMA_PAUSE_C', 69)
        self.resume_c = _env_f(env, 'S22_LLAMA_RESUME_C', 63)
        self.pause_max_s = _env_f(env, 'S22_LLAMA_PAUSE_MAX_S', 45)
        self.temp: float | None = None
        self.paused_pid: int | None = None
        self.paused_at = 0.0
        self.strikes = 0
        self.hot_hold = False          # after THERMAL-STOP: new generation requests get 503 until below pace_c
        self.hot_hold_at = 0.0
        self.hold_s = _env_f(env, 'S22_LLAMA_HOLD_S', 120)    # the hold also expires after this long
        self.paused_total = 0.0        # seconds spent paused so far (request deadlines do not count them)
        self.epoch = 0                 # number of PAUSEs so far
        self.lock = threading.Lock()

    def read(self) -> float | None:
        t = self.temp_fn()
        self.temp = t
        return t

    @property
    def paused(self) -> bool:
        return self.paused_pid is not None

    def paused_seconds(self) -> float:
        extra = self.clock() - self.paused_at if self.paused_pid is not None else 0.0
        return self.paused_total + extra

    def clear_pause(self) -> None:
        """End a pause without signalling (caller holds self.lock or the group is gone)."""
        if self.paused_pid is not None:
            self.paused_total += max(self.clock() - self.paused_at, 0.0)
            self.paused_pid = None

    def pace_wait(self) -> float:
        """Before forwarding a new generation request: wait (<= pace_max_s) until below pace_c. Returns seconds waited."""
        if not self.enabled:
            return 0.0
        t = self.read()
        if t is None or (t < self.pace_c and not self.paused):
            return 0.0
        t0 = self.clock()
        t_start = t
        while self.clock() - t0 < self.pace_max_s:
            self.sleep(1.0)
            t = self.read()
            if t is None or (t < self.pace_c and not self.paused):
                break
        waited = round(self.clock() - t0, 1)
        self.od.log(event='PACE', temp=t_start, temp_end=t, waited_s=waited, pace_c=self.pace_c)
        return waited

    def refuse(self) -> bool:
        """True while a THERMAL-STOP hold is in force (new generation requests are answered 503 thermal)."""
        if not (self.enabled and self.hot_hold):
            return False
        t = self.read()
        if t is None or t < self.pace_c or self.clock() - self.hot_hold_at >= self.hold_s:
            self.hot_hold = False          # cooled, sensors lost, or the hold simply expired
        return self.hot_hold

    def tick(self) -> None:
        """One 1 Hz step: pause a hot backend, resume a paused one, or stop it for good."""
        if not self.enabled or self.od.shutting_down:
            return
        t = self.read()
        stop_t = None
        with self.lock:
            proc = self.od.proc
            pid = proc.pid if proc is not None and proc.poll() is None else None
            now = self.clock()
            if t is None:
                if self.paused_pid is not None:        # sensors lost while paused: never stay SIGSTOPped
                    self.od.signal_group(self.paused_pid, signal.SIGCONT)
                    self.od.log(event='RESUME', temp=None, pid=self.paused_pid,
                                paused_s=round(now - self.paused_at, 1), reason='no_sensor')
                    self.clear_pause()
                return
            if self.paused_pid is not None and pid != self.paused_pid:
                self.od.signal_group(self.paused_pid, signal.SIGCONT)   # stale group: harmless if gone
                self.clear_pause()
            if self.paused_pid is None:
                if pid is not None and t >= self.pause_c:
                    if self.od.signal_group(pid, signal.SIGSTOP):
                        self.paused_pid, self.paused_at = pid, now
                        self.epoch += 1
                        self.od.log(event='PAUSE', temp=t, pid=pid, pause_c=self.pause_c, strikes=self.strikes)
                elif t < self.pause_c:
                    self.strikes = 0
                return
            waited = now - self.paused_at
            if t < self.resume_c or waited >= self.pause_max_s:
                still_hot = t >= self.pause_c
                self.od.signal_group(self.paused_pid, signal.SIGCONT)
                self.od.log(event='RESUME', temp=t, pid=self.paused_pid, paused_s=round(waited, 1),
                            reason='cooled' if t < self.resume_c else 'timeout')
                self.clear_pause()
                self.strikes = self.strikes + 1 if still_hot else 0
                if self.strikes >= 2:
                    self.strikes = 0
                    stop_t = t
        if stop_t is not None:                         # outside the lock: abort_all may block on a stalled client
            self.thermal_stop(stop_t)

    def thermal_stop(self, t: float) -> None:
        self.od.signal_group(self.od.proc.pid if self.od.proc else 0, signal.SIGCONT)
        self.hot_hold, self.hot_hold_at = True, self.clock()
        n = self.od.abort_all('thermal')
        self.od.log(event='THERMAL-STOP', temp=t, aborted=n)
        threading.Thread(target=self.od.unload, args=('thermal',), daemon=True).start()

    def loop(self, stop: threading.Event) -> None:
        while not stop.wait(1.0):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001  the guard must never die
                self.od.log(event='guard_error', error=str(e)[:200])


def pin_cpus_fn(cpus: set[int]):
    def pin() -> None:
        try:
            os.sched_setaffinity(0, cpus)
        except OSError:
            pass
    return pin


def backend_argv(cfg_path: Path = KEEPALIVE_CONFIG) -> list[str]:
    """llama-server argv: the keepalive "llama_backend" definition if any, with --port BACKEND_PORT."""
    try:
        argv = json.loads(cfg_path.read_text())['service_defs']['llama_backend']['argv']
    except (OSError, ValueError, KeyError, TypeError):
        argv = list(DEFAULT_ARGV)
    argv = [str(a) for a in argv]
    if '--port' in argv:
        argv[argv.index('--port') + 1] = str(BACKEND_PORT)
    else:
        argv += ['--port', str(BACKEND_PORT)]
    if '-t' in argv:
        argv[argv.index('-t') + 1] = COOL_THREADS
    if '-np' in argv:                      # 2 slots (same total -c): side requests stop evicting the chat's KV cache
        argv[argv.index('-np') + 1] = str(SLOTS)
    else:
        argv += ['-np', str(SLOTS)]
    if '--slot-save-path' not in argv:
        argv += ['--slot-save-path', SLOT_ARG]
    if '--cache-reuse' not in argv:
        argv += ['--cache-reuse', '256']
    return argv


def threads_batch(state: Path) -> str | None:
    """The prefill thread count to add (-tb), or None (llama-server then uses -t for prefill too)."""
    raw = os.environ.get('S22_LLAMA_THREADS_BATCH')
    if raw is None:
        try:
            raw = (state / THREADS_BATCH_FILE).read_text()
        except OSError:
            return None
    try:
        n = int(str(raw).strip())
    except ValueError:
        return None
    if not 1 <= n <= len(COOL_CPUS) or str(n) == COOL_THREADS:
        return None
    return str(n)


def with_threads_batch(argv: list[str], tb: str | None) -> list[str]:
    argv = list(argv)
    if tb is None:
        return argv
    for flag in ('-tb', '--threads-batch'):
        if flag in argv and argv.index(flag) + 1 < len(argv):
            argv[argv.index(flag) + 1] = tb
            return argv
    return argv + ['-tb', tb]


# llama-server's own accounting in the last chunk of every answer (2026-11-04): cache_n = prompt tokens reused
# from the slot's KV cache, prompt_n = tokens it had to prefill. Logged per request, so a slow first token can
# be told apart: a cache miss (big prompt_n) or a slow prefill of a small new tail.
TIMING_RE = re.compile(rb'"(cache_n|prompt_n|prompt_ms|predicted_n|predicted_per_second)"\s*:\s*([0-9]+(?:\.[0-9]+)?)')


def backend_timings(tail: bytes) -> dict:
    out = {}
    for k, v in TIMING_RE.findall(tail or b''):            # the last occurrence (the final chunk) wins
        out[k.decode()] = round(float(v), 1) if b'.' in v else int(v)
    return out


def argv_value(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else None


def slot_host_dir(argv: list[str]) -> Path:
    """Host path of --slot-save-path (the server runs chrooted into the llama-vulkan dir)."""
    arg = argv_value(argv, '--slot-save-path') or SLOT_ARG
    for i, a in enumerate(argv):
        if a.endswith('s22-gpu-exec-isolated') and i + 1 < len(argv):
            return Path(argv[i + 1]) / arg.lstrip('/')
    return Path(arg)


def model_tag(argv: list[str]) -> str:
    """What the KV state depends on besides the prompt: model file (name + size), context, KV types."""
    m = argv_value(argv, '-m') or ''
    size = ''
    for i, a in enumerate(argv):
        if a.endswith('s22-gpu-exec-isolated') and i + 1 < len(argv):
            try:
                size = str((Path(argv[i + 1]) / m.lstrip('/')).stat().st_size)
            except OSError:
                pass
    return '|'.join([m, size] + [f'{f}={argv_value(argv, f)}' for f in ('-c', '-np', '-ctk', '-ctv', '-fa')])


def extract_prefix(body: dict) -> dict | None:
    """The stable part of a chat request: leading system/developer messages, tools and the knobs that
    change the rendered template. None if too small to be worth caching."""
    msgs = body.get('messages')
    if not isinstance(msgs, list):
        return None
    lead = []
    for m in msgs:
        if isinstance(m, dict) and m.get('role') in ('system', 'developer'):
            lead.append(m)
        else:
            break
    tools = body.get('tools') or []
    spec = {'system': lead, 'tools': tools}
    for k in ('chat_template_kwargs', 'reasoning_effort', 'tool_choice', 'parallel_tool_calls', 'model'):
        if k in body:
            spec[k] = body[k]
    if len(json.dumps(spec, sort_keys=True)) < MIN_PREFIX_CHARS or not lead:
        return None
    return spec


def prefix_key(spec: dict, tag: str) -> str:
    return hashlib.sha256((json.dumps(spec, sort_keys=True, ensure_ascii=False) + '\n' + tag).encode()).hexdigest()


def warm_body(spec: dict, n_predict: int = 1) -> dict:
    """A request that renders exactly the stable prefix, then a minimal user turn."""
    b = {'messages': list(spec['system']) + [{'role': 'user', 'content': '.'}], 'tools': spec['tools'],
         'stream': False, 'temperature': 0, 'max_tokens': n_predict, 'cache_prompt': True}
    for k in ('chat_template_kwargs', 'reasoning_effort', 'model'):
        if k in spec:
            b[k] = spec[k]
    if not b['tools']:
        del b['tools']
    return b


def clip(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    head = max(n - n // 4, 0)
    return text[:head] + ' [...] ' + text[len(text) - (n - head):]


def lean_user_text(text: str) -> str:
    """The owner's words without OpenUnum's per-turn scaffolding. OpenUnum sends a user turn as
    [session digest] <openunum_turn_context>...</openunum_turn_context> WORDS [directive blocks]."""
    before, sep, after = text.partition('</openunum_turn_context>')
    if not sep:
        before, after = '', text
    before = before.split('<openunum_turn_context>', 1)[0]
    parts = after.split(DIRECTIVE)
    words = parts[0].strip()
    if not words and not before.lstrip().startswith('## Session digest'):
        words = before.strip()
    if words.startswith('## Session digest'):
        words = ''
    if words:
        return words
    # a message made only of directives (continuations, nudges): keep the first one, short
    rest = [p.strip() for p in parts[1:] if p.strip()]
    return clip(rest[0], 400) if rest else ''


def wants_lean(body: dict) -> bool:
    """The agent controller turn (tools, or a big system prompt). OpenUnum's small side requests (fact
    extraction, titles, verdicts: no tools, short system prompt) keep their own instructions."""
    if body.get('tools'):
        return True
    msgs = [m for m in (body.get('messages') or []) if isinstance(m, dict)]
    return sum(len(str(m.get('content') or '')) for m in msgs if m.get('role') in ('system', 'developer')) > LEAN_MIN_SYSTEM


def raw_key(m: dict) -> str:
    return hashlib.sha256(json.dumps([m.get('role'), m.get('content'), m.get('tool_calls'), m.get('tool_call_id')],
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def lean_message(m: dict) -> dict:
    """One history message, clipped by role only (never by position), so its bytes never change later."""
    m = dict(m)
    c = m.get('content')
    if isinstance(c, str):
        if m.get('role') == 'user':
            c = clip(lean_user_text(c), LEAN_CLIP_USER)
        elif m.get('role') == 'tool':
            c = clip(c, LEAN_CLIP_TOOL)
        else:
            c = clip(c, LEAN_CLIP_OLD)
        m['content'] = c
    return m


class LeanWindow:
    """Append-only history for the local model, so llama-server's prompt cache reuses earlier turns.
    A sliding window re-prefills the whole history every turn (measured 11-04: cache_n 675 / prompt_n 428).
    Here the window start stays where it was while the conversation grows (matched by message content,
    even if OpenUnum itself slides), every message keeps the bytes it had when it entered, and the
    start only moves when the window passes LEAN_MAX_MSGS: then it is cut back to LEAN_KEEP_MSGS in one
    block, which costs one full re-prefill every ~(MAX-KEEP)/2 = 5 turns instead of every turn."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.msgs: list[dict | None] = []
        self.lock = threading.Lock()

    def start_for(self, keys: list[str]) -> int:
        old = self.keys
        if not old:
            return 0
        for i, k in enumerate(keys):                 # our first message is still in the conversation
            if k == old[0]:
                m = min(len(old), len(keys) - i)
                if keys[i:i + m] == old[:m]:
                    return i
        for j in range(1, len(old)):                  # the conversation slid past our first message(s)
            m = min(len(old) - j, len(keys))
            if m > 0 and keys[:m] == old[j:j + m]:
                return 0
        return 0                                      # another conversation: start afresh

    def select(self, rest: list[dict]) -> list[dict]:
        with self.lock:
            keys = [raw_key(m) for m in rest]
            known = dict(zip(self.keys, self.msgs))
            start = self.start_for(keys)
            if len(rest) - start > LEAN_MAX_MSGS:
                start = len(rest) - LEAN_KEEP_MSGS
            while start > 0 and rest[start].get('role') == 'tool':
                start -= 1                            # keep the assistant tool call its results belong to
            while start < len(rest) and rest[start].get('role') == 'tool':
                start += 1
            last_user = max((i for i, m in enumerate(rest) if m.get('role') == 'user'), default=-1)
            kept: list[dict | None] = []
            for i in range(start, len(rest)):
                if keys[i] in known:
                    lm = known[keys[i]]
                else:
                    lm = lean_message(rest[i])
                    if rest[i].get('role') == 'user' and not (lm.get('content') or '').strip() and i != last_user:
                        lm = None
                kept.append(lm)
            self.keys, self.msgs = keys[start:], kept
            return [m for m in kept if m is not None]


WINDOW = LeanWindow()


def lean_request(body: dict, today: str | None = None, window: LeanWindow | None = None) -> dict:
    """What the local model gets instead of the full controller request (see module doc)."""
    msgs = [m for m in (body.get('messages') or []) if isinstance(m, dict)]
    rest = [dict(m) for m in msgs if m.get('role') not in ('system', 'developer')]
    if window is not None:
        return _lean_finish(body, window.select(rest), today)
    cut = max(len(rest) - LEAN_KEEP_MSGS, 0)
    while cut > 0 and rest[cut].get('role') == 'tool':
        cut -= 1                                  # keep the assistant tool call its results belong to
    rest = rest[cut:]
    while rest and rest[0].get('role') == 'tool':
        rest.pop(0)
    last_user = max((i for i, m in enumerate(rest) if m.get('role') == 'user'), default=-1)
    out = []
    for i, m in enumerate(rest):
        c = m.get('content')
        if isinstance(c, str):
            if m.get('role') == 'user':
                c = lean_user_text(c)
                if i != last_user:
                    c = clip(c, LEAN_CLIP_OLD)
            elif m.get('role') == 'tool':
                c = clip(c, LEAN_CLIP_TOOL if i > last_user else LEAN_CLIP_OLD)
            elif i < last_user:
                c = clip(c, LEAN_CLIP_OLD)
            m['content'] = c
        if m.get('role') == 'user' and not (c or '').strip() and i != last_user:
            continue
        out.append(m)
    return _lean_finish(body, out, today)


def _lean_finish(body: dict, out: list, today: str | None) -> dict:
    b = dict(body)
    b['cache_prompt'] = True                      # reuse the KV cache of the previous turn's prefix
    system = LEAN_SYSTEM.format(date=today or time.strftime('%Y-%m-%d'))
    # protect the system prompt + tool schemas if llama-server ever shifts the context (~3 chars/token)
    b.setdefault('n_keep', (len(system) + len(json.dumps(body.get('tools') or [])) ) // 3)
    b['messages'] = [{'role': 'system', 'content': system}] + out
    mt = b.get('max_tokens') or b.get('n_predict')
    b['max_tokens'] = min(int(mt), LEAN_MAX_TOKENS) if isinstance(mt, (int, float)) and mt > 0 else LEAN_MAX_TOKENS
    b.pop('n_predict', None)
    return b


def set_body(head: bytes, body: bytes) -> bytes:
    """Replace the body of a Content-Length request."""
    hdr = head.partition(b'\r\n\r\n')[0]
    lines = [ln for ln in hdr.split(b'\r\n') if ln.partition(b':')[0].strip().lower() != b'content-length']
    return b'\r\n'.join(lines + [b'Content-Length: ' + str(len(body)).encode()]) + b'\r\n\r\n' + body


def force_close(head: bytes) -> bytes:
    """One request per connection: OpenUnum's HTTP client keeps connections alive, and every request after
    the first on a kept-alive connection used to flow through the byte relay uninspected (no lean rewrite,
    no prefix learning, no logging). With Connection: close the backend ends the connection after its
    response and the client opens a new one for the next request."""
    hdr, sep, rest = head.partition(b'\r\n\r\n')
    if not sep:
        return head
    lines = [ln for ln in hdr.split(b'\r\n') if ln.partition(b':')[0].strip().lower() not in (b'connection', b'keep-alive')]
    return b'\r\n'.join(lines + [b'Connection: close']) + b'\r\n\r\n' + rest


def pin_cool_cpus() -> None:   # Popen preexec_fn: runs in the child before exec
    try:
        os.sched_setaffinity(0, COOL_CPUS)
    except OSError:
        pass


def retry_key(head: bytes) -> str | None:
    """Identity of a generation request for the retry budget: hash of its messages (or prompt)."""
    body = head.partition(b'\r\n\r\n')[2]
    try:
        j = json.loads(body)
    except ValueError:
        return None
    if not isinstance(j, dict):
        return None
    what = j['messages'] if 'messages' in j else j.get('prompt')
    if what is None:
        return None
    return hashlib.sha256(json.dumps(what, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def pgroup_cpu_ticks(pgid: int) -> int:
    """utime+stime (clock ticks) of every live process in process group pgid."""
    total = 0
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        try:
            with open(f'/proc/{p}/stat') as f:
                fields = f.read().rsplit(')', 1)[1].split()
            if int(fields[2]) == pgid:
                total += int(fields[11]) + int(fields[12])
        except (OSError, IndexError, ValueError):
            pass
    return total


def cmdline(pid: int) -> str:
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return f.read().replace(b'\0', b' ').decode('utf-8', 'replace')
    except OSError:
        return ''


# -- spoken notice when the guard cuts a streamed chat completion
CUT_NOTICE_EN = ' ... I have to stop here, the phone is too hot. Ask me again in a minute.'
CUT_NOTICE_GR = ' ... \u03a0\u03c1\u03ad\u03c0\u03b5\u03b9 \u03bd\u03b1 \u03c3\u03c4\u03b1\u03bc\u03b1\u03c4\u03ae\u03c3\u03c9 \u03b5\u03b4\u03ce, \u03c4\u03bf \u03c4\u03b7\u03bb\u03ad\u03c6\u03c9\u03bd\u03bf \u03b6\u03b5\u03c3\u03c4\u03b1\u03af\u03bd\u03b5\u03c4\u03b1\u03b9. \u03a1\u03ce\u03c4\u03b7\u03c3\u03ad \u03bc\u03b5 \u03be\u03b1\u03bd\u03ac \u03c3\u03b5 \u03ad\u03bd\u03b1 \u03bb\u03b5\u03c0\u03c4\u03cc.'
GREEK_RE = re.compile('[\u0370-\u03ff\u1f00-\u1fff]')


def cut_notice_texts() -> tuple[str, str]:
    """(english, greek) notice; an empty string disables the notice (then a cut stream just ends, as before)."""
    return (os.environ.get('S22_LLAMA_CUT_NOTICE_EN', CUT_NOTICE_EN), os.environ.get('S22_LLAMA_CUT_NOTICE_GR', CUT_NOTICE_GR))


def request_wants_stream(head: bytes) -> bool:
    line = head.split(b'\r\n', 1)[0].decode('latin-1', 'replace').split(' ')
    path = (line + ['', ''])[1].split('?', 1)[0]
    return line[0] == 'POST' and path in CHAT_PATHS and bool(STREAM_RE.search(head.partition(b'\r\n\r\n')[2]))


class SSEReframer:
    """Forwards a chunked text/event-stream response to the client as whole SSE events, each in a chunk of OUR
    framing (the backend's own chunk boundaries do not line up with recv() calls or with events). A partial event
    at the tail is withheld, so at any moment the client has received a valid chunked body that ends on an event
    boundary: the guard can append a notice, [DONE] and the zero chunk. Anything that is not a chunked 200 event
    stream (errors, JSON, content-length) is passed through raw. Not thread safe: call under send_lock."""

    def __init__(self) -> None:
        self.raw = b''
        self.head = b''
        self.mode: str | None = None       # None (reading headers) | 'raw' | 'sse'
        self.header_sent = False
        self.state, self.remaining = 'size', 0
        self.dec = b''
        self.done = False                  # the backend's terminal chunk was seen
        self.closed = False                # ... and our terminal chunk was written
        self.text = ''
        self.meta: dict = {}

    def feed(self, data: bytes) -> bytes:
        if self.mode == 'raw':
            return data
        self.raw += data
        if self.mode is None:
            hdr, sep, rest = self.raw.partition(b'\r\n\r\n')
            if not sep:
                return b''
            low = hdr.lower()
            if b' 200' in hdr.split(b'\r\n', 1)[0] and b'transfer-encoding: chunked' in low and b'text/event-stream' in low:
                self.mode, self.head, self.raw = 'sse', hdr + sep, rest
            else:
                self.mode = 'raw'
                out, self.raw = self.raw, b''
                return out
        return self._decode()

    def _decode(self) -> bytes:
        if self.closed:
            return b''
        while not self.done:
            if self.state == 'size':
                i = self.raw.find(b'\r\n')
                if i < 0:
                    break
                try:
                    n = int(self.raw[:i].split(b';')[0].strip() or b'0', 16)
                except ValueError:
                    n = 0
                self.raw = self.raw[i + 2:]
                if n == 0:
                    self.done = True
                    break
                self.state, self.remaining = 'data', n
            elif self.state == 'data':
                take, self.raw = self.raw[:self.remaining], self.raw[self.remaining:]
                self.dec += take
                self.remaining -= len(take)
                if self.remaining:
                    break
                self.state = 'crlf'
            else:
                if len(self.raw) < 2:
                    break
                self.raw, self.state = self.raw[2:], 'size'
        cut = len(self.dec) if self.done else (self.dec.rfind(b'\n\n') + 2 if b'\n\n' in self.dec else 0)
        self.closed = self.done
        if cut <= 0:
            return b'' if not self.done else self._wrap(b'') + b'0\r\n\r\n'
        payload, self.dec = self.dec[:cut], self.dec[cut:]
        self._observe(payload)
        out = self._wrap(b'%x\r\n' % len(payload) + payload + b'\r\n')
        return out + b'0\r\n\r\n' if self.done else out

    def _wrap(self, chunk: bytes) -> bytes:
        if self.header_sent:
            return chunk
        self.header_sent = True
        return self.head + chunk

    def _observe(self, payload: bytes) -> None:
        for ev in payload.decode('utf-8', 'replace').split('\n\n'):
            if not ev.startswith('data:') or ev[5:].strip() == '[DONE]':
                continue
            try:
                j = json.loads(ev[5:])
            except ValueError:
                continue
            if not isinstance(j, dict):
                continue
            for k in ('id', 'model', 'created'):
                if k in j:
                    self.meta[k] = j[k]
            for c in j.get('choices') or []:
                d = (c or {}).get('delta') or {}
                self.text += str(d.get('content') or '') + str(d.get('reasoning_content') or '')

    def eof_flush(self) -> bytes:
        """The backend closed without a terminal chunk (crash): hand over the headers if nothing was sent, no more."""
        return b'' if self.mode != 'sse' or self.header_sent else self._wrap(b'')

    def cut_ending(self, request_body: bytes) -> tuple[bytes, str] | None:
        """Bytes that end the stream properly after a thermal cut, and the language; None if not applicable."""
        if self.mode != 'sse' or not self.header_sent or self.done:
            return None
        en, gr = cut_notice_texts()
        if not (en or gr):
            return None
        sample = self.text
        if not sample:
            try:
                msgs = [m for m in json.loads(request_body).get('messages', []) if isinstance(m, dict) and m.get('role') == 'user']
                c = msgs[-1].get('content') if msgs else ''
                sample = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            except (ValueError, AttributeError, IndexError):
                sample = ''
        lang = 'gr' if GREEK_RE.search(sample) else 'en'
        text = gr if lang == 'gr' else en
        if not text:
            return None
        base = {'id': self.meta.get('id', 'chatcmpl-s22cut'), 'object': 'chat.completion.chunk',
                'created': self.meta.get('created', int(time.time())), 'model': self.meta.get('model', 's22-local')}
        c1 = dict(base, choices=[{'index': 0, 'delta': {'content': text}, 'finish_reason': None}])
        c2 = dict(base, choices=[{'index': 0, 'delta': {}, 'finish_reason': 'length'}])
        body = ''.join('data: ' + json.dumps(c, ensure_ascii=False) + '\n\n' for c in (c1, c2)) + 'data: [DONE]\n\n'
        raw = body.encode()
        return b'%x\r\n' % len(raw) + raw + b'\r\n0\r\n\r\n', lang


THERMAL_BODY = json.dumps({'error': {'type': 'thermal', 'message': 's22-llama-ondemand: phone too hot, local model '
                           'stopped; use the remote model'}}).encode()


def http_response(status: str, body: bytes, ctype: str = 'application/json') -> bytes:
    return (f'HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n'
            'Connection: close\r\n\r\n').encode() + body


class OnDemand:
    def __init__(self, idle_s: float = 600, argv: list[str] | None = None, backend_port: int = BACKEND_PORT,
                 hold: Path = HOLD, state: Path = STATE, start_timeout_s: float = 120, clock=time.monotonic,
                 mid_cap: tuple[Path, int] | None = (MID_MAX_FREQ, MID_CAP_KHZ), preexec=pin_cool_cpus,
                 lean: bool | None = None, first_s: float | None = None, max_s: float | None = None,
                 retry_max: int | None = None, retry_window_s: float | None = None,
                 guard_env=None, temp_fn=read_temp_c, guard_sleep=time.sleep, sig_fn=None):
        self.preexec = preexec
        self.sig_fn = sig_fn or os.killpg
        self.shutting_down = False
        self.first_s = REQ_FIRST_S if first_s is None else first_s
        self.max_s = REQ_MAX_S if max_s is None else max_s
        self.retry_max = RETRY_MAX if retry_max is None else retry_max
        self.retry_window_s = RETRY_WINDOW_S if retry_window_s is None else retry_window_s
        self.budget: dict[str, list[float]] = {}
        self.budget_lock = threading.Lock()
        self.inflight: dict[str, dict] = {}          # rid -> {t0, key, path, abort}
        self.inflight_lock = threading.Lock()
        self.rid_seq = 0
        self.lean_default = LEAN_DEFAULT if lean is None else lean
        self.idle_s, self.backend_port, self.hold, self.state = idle_s, backend_port, hold, state
        self.argv = argv or backend_argv()
        self.start_timeout_s = start_timeout_s
        self.clock = clock
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.count_lock = threading.Lock()
        self.active = 0
        self.inhibit_path = AUTOSLEEP_INHIBIT
        self.guard = ThermalGuard(self, env=guard_env, temp_fn=temp_fn, sleep=guard_sleep, clock=clock)
        self.last_use = clock()
        self.cache: dict[str, bytes] = {}
        self.loads = 0
        self.mid_cap = mid_cap
        self.saved_mid_max: str | None = None
        # prompt precache (only when the backend argv has --slot-save-path)
        self.precache = '--slot-save-path' in self.argv
        self.slot_dir = slot_host_dir(self.argv)
        self.tag = model_tag(self.argv)
        self.prefix_dir = state / 'prefix'
        self.warm_lock = threading.Lock()
        self.index_lock = threading.Lock()
        self.warming: tuple[str, http.client.HTTPConnection] | None = None
        self.warm_failed: dict[str, float] = {}
        self.warm_n_predict = int(os.environ.get('S22_LLAMA_WARM_NPREDICT', '1'))
        self.index: dict = {'current': None, 'keys': {}}
        self.armer_for: str | None = None
        self.dirty = False
        self.last_user = ''     # log aid only (racy under concurrency, fine)
        try:
            state.mkdir(parents=True, exist_ok=True)
            self.cache = {k: bytes.fromhex(v) for k, v in json.loads((state / 'cache.json').read_text()).items()}
        except (OSError, ValueError):
            pass
        try:
            self.prefix_dir.mkdir(parents=True, exist_ok=True)
            self.index = json.loads((self.prefix_dir / 'index.json').read_text())
        except (OSError, ValueError):
            pass
        try:
            self.budget = {k: [float(t) for t in v] for k, v in
                           json.loads((state / 'budget.json').read_text()).items()}
        except (OSError, ValueError, AttributeError, TypeError):
            self.budget = {}

    # -- restart-safe limits: retry budget, in-flight requests, backend pid
    def save_json(self, name: str, obj) -> None:
        try:
            tmp = self.state / (name + '.tmp')
            tmp.write_text(json.dumps(obj))
            os.replace(tmp, self.state / name)
        except OSError:
            pass

    def budget_count(self, key: str | None) -> int:
        if not key or not self.retry_max:
            return 0
        now = time.time()
        with self.budget_lock:
            return len([t for t in self.budget.get(key, []) if now - t < self.retry_window_s])

    def budget_record(self, key: str | None, failed: bool) -> None:
        if not key:
            return
        now = time.time()
        with self.budget_lock:
            if failed:
                self.budget[key] = [t for t in self.budget.get(key, []) if now - t < self.retry_window_s] + [now]
            elif key not in self.budget:
                return
            else:
                self.budget.pop(key, None)
            self.budget = {k: v for k, v in self.budget.items() if v and now - v[-1] < self.retry_window_s}
            snap = dict(self.budget)
        self.save_json('budget.json', snap)

    def save_inflight(self) -> None:
        with self.inflight_lock:
            snap = {rid: {k: v for k, v in r.items() if k != 'abort'} for rid, r in self.inflight.items()}
        self.save_json('active.json', snap)

    def reap_previous(self) -> dict:
        """Proxy start: kill a backend the previous proxy left running (exact pid, cmdline checked) and
        count the requests it was serving as failures (their retry budget survives the restart)."""
        out = {'orphan': None, 'interrupted': 0}
        try:
            d = json.loads((self.state / 'backend.json').read_text())
        except (OSError, ValueError):
            d = None
        if isinstance(d, dict) and d.get('pid'):
            pid = int(d['pid'])
            mine = self.proc is not None and self.proc.pid == pid
            marker = os.path.basename(self.argv[1] if len(self.argv) > 1 else self.argv[0])
            c = cmdline(pid)
            if not mine and c and (marker in c or 'llama-server' in c):
                try:
                    os.killpg(pid, signal.SIGCONT)       # a stopped group would not get the SIGTERM
                    os.killpg(pid, signal.SIGTERM)
                    for _ in range(50):
                        time.sleep(0.1)
                        if not cmdline(pid):
                            break
                    else:
                        os.killpg(pid, signal.SIGKILL)
                    out['orphan'] = pid
                    self.log(event='orphan_killed', pid=pid, cmd=c[:120])
                except (ProcessLookupError, PermissionError) as e:
                    self.log(event='orphan_kill_failed', pid=pid, error=str(e))
            try:
                (self.state / 'backend.json').unlink()
            except OSError:
                pass
        try:
            act = json.loads((self.state / 'active.json').read_text())
        except (OSError, ValueError):
            act = {}
        for rid, r in (act.items() if isinstance(act, dict) else []):
            self.budget_record(r.get('key'), failed=True)
            out['interrupted'] += 1
            self.log(event='interrupted', rid=rid, key=r.get('key'), age_s=round(time.time() - float(r.get('t0', 0)), 1))
        self.save_json('active.json', {})
        return out

    def signal_group(self, pgid: int, sig: int) -> bool:
        """Signal the backend's own process group (the pid this proxy started). No locks: the guard must be able
        to SIGCONT while ensure_backend holds self.lock polling a stopped backend."""
        if not pgid:
            return False
        try:
            self.sig_fn(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def emergency_stop(self) -> None:
        """SIGTERM/SIGINT path. Takes NO lock (a request thread may hold self.lock for minutes, waiting on a
        stopped backend, and this runs in a signal handler on the main thread): SIGCONT, TERM, KILL after the
        usual grace, restore the clock cap. Bounded to ~15 s."""
        self.shutting_down = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            pid = proc.pid
            self.signal_group(pid, signal.SIGCONT)   # first: a stopped group never handles SIGTERM
            self.signal_group(pid, signal.SIGTERM)
            self.signal_group(pid, signal.SIGCONT)   # again, in case a guard tick re-stopped it in between
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                self.signal_group(pid, signal.SIGKILL)
                try:
                    proc.wait(4)
                except subprocess.TimeoutExpired:
                    pass
            self.log(event='unload', pid=pid, reason='shutdown')
        self.restore_clock()
        try:
            (self.state / 'backend.json').unlink()
        except OSError:
            pass

    def abort_all(self, reason: str) -> int:
        with self.inflight_lock:
            fns = [r['abort'] for r in self.inflight.values() if r.get('abort')]
        for fn in fns:
            fn(reason)
        return len(fns)

    def check_stuck(self, wait_s: float = 3.0, window_s: float = 4.0) -> float | None:
        """After an abort: the backend must go idle. Still burning CPU with nothing in flight -> unload."""
        time.sleep(wait_s)
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return None
        a = pgroup_cpu_ticks(proc.pid)
        time.sleep(window_s)
        b = pgroup_cpu_ticks(proc.pid)
        pct = 100.0 * (b - a) / (os.sysconf('SC_CLK_TCK') * window_s)
        self.log(event='after_abort_cpu', pid=proc.pid, pct=round(pct, 1), active=self.active)
        if pct > STUCK_CPU_PCT and self.active == 0:
            self.log(event='stuck_backend', pid=proc.pid, pct=round(pct, 1))
            self.unload('stuck_after_abort')
        return pct

    # -- log / status
    def log(self, **rec) -> None:
        rec['t'] = round(time.time(), 3)
        try:
            with open(self.state / 'ondemand.jsonl', 'a') as f:
                f.write(json.dumps(rec, sort_keys=True) + '\n')
        except OSError:
            pass

    def status(self) -> dict:
        return {'loaded': self.running(), 'pid': self.proc.pid if self.running() else None,
                'active': self.active, 'idle_for_s': round(self.clock() - self.last_use),
                'idle_s': self.idle_s, 'loads': self.loads, 'held': self.hold.exists(),
                'cached': sorted(self.cache), 'precache': self.precache,
                'prefixes': {k[:12]: v for k, v in self.index.get('keys', {}).items()},
                'current': (self.index.get('current') or '')[:12], 'warming': bool(self.warming),
                'limits': {'first_s': self.first_s, 'max_s': self.max_s, 'retry_max': self.retry_max,
                           'retry_window_s': self.retry_window_s},
                'inflight': len(self.inflight), 'budget_keys': len(self.budget),
                'guard': {'enabled': self.guard.enabled, 'temp': self.guard.temp, 'paused': self.guard.paused,
                          'hold': self.guard.hot_hold}}

    # -- cool profile: cap the mid cluster while the model is loaded
    def cap_clock(self) -> None:
        if not self.mid_cap or self.saved_mid_max is not None:
            return
        path, khz = self.mid_cap
        try:
            self.saved_mid_max = path.read_text().strip()
            path.write_text(str(khz))
            self.log(event='clock_cap', khz=khz, was=self.saved_mid_max)
        except OSError as e:
            self.saved_mid_max = None
            self.log(event='clock_cap_failed', error=str(e))

    def restore_clock(self) -> None:
        if not self.mid_cap or self.saved_mid_max is None:
            return
        try:
            self.mid_cap[0].write_text(self.saved_mid_max)
            self.log(event='clock_restore', khz=self.saved_mid_max)
        except OSError as e:
            self.log(event='clock_restore_failed', error=str(e))
        self.saved_mid_max = None

    # -- backend
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def backend_healthy(self, timeout: float = 1.0) -> bool:
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{self.backend_port}/health', timeout=timeout) as r:
                return r.status < 500
        except Exception:  # noqa: BLE001
            return False

    def ensure_backend(self, want_key: str | None = None) -> bool:
        with self.lock:
            if self.shutting_down:
                return False
            if self.running() and self.guard.paused:
                # SIGSTOPped by the thermal guard: /health cannot answer. Wait for the resume and relay; do not
                # run refresh_cache/restore_slot over the slot of a request that is still streaming.
                end = time.monotonic() + self.guard.pause_max_s + 10
                while self.running() and self.guard.paused and not self.shutting_down and time.monotonic() < end:
                    time.sleep(0.2)
                if self.running():
                    return True
            if self.running() and self.backend_healthy():
                return True
            if self.hold.exists():
                return False
            if not self.running() and self.guard.refuse():
                return False                           # thermal hold: no (re)load while hot
            if not self.running():
                t0 = self.clock()
                log = open(self.state / 'llama-server.log', 'ab')
                self.cap_clock()
                tb = threads_batch(self.state)
                self.proc = subprocess.Popen(with_threads_batch(self.argv, tb), stdin=subprocess.DEVNULL,
                                             stdout=log, stderr=log, start_new_session=True,
                                             preexec_fn=self.preexec)
                log.close()
                self.loads += 1
                self.log(event='load', pid=self.proc.pid, threads_batch=tb)
                self.save_json('backend.json', {'pid': self.proc.pid, 't': time.time()})
            deadline = self.clock() + self.start_timeout_s
            while self.clock() < deadline:
                if self.backend_healthy():
                    self.log(event='ready', pid=self.proc.pid, load_s=round(self.clock() - t0, 2)
                             if 't0' in locals() else None)
                    self.refresh_cache()
                    self.restore_slot(want_key)
                    return True
                if self.shutting_down:
                    return False
                if not self.running():
                    self.log(event='load_failed', rc=self.proc.returncode)
                    self.restore_clock()
                    return False
                time.sleep(0.2)
            self.log(event='load_timeout')
            return False

    def refresh_cache(self) -> None:
        for path in CACHED:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{self.backend_port}{path}', timeout=3) as r:
                    if r.status == 200:
                        self.cache[path] = r.read()
            except Exception:  # noqa: BLE001
                pass
        try:
            (self.state / 'cache.json').write_text(json.dumps({k: v.hex() for k, v in self.cache.items()}))
        except OSError:
            pass

    def unload(self, reason: str) -> None:
        with self.lock:
            if not self.running():
                self.restore_clock()      # e.g. the guardian stopped the server
                return
            pid = self.proc.pid
            self.signal_group(pid, signal.SIGCONT)   # never leave (or kill) a stopped group: SIGCONT first
            with self.guard.lock:
                self.guard.clear_pause()
            try:
                self.sig_fn(pid, signal.SIGTERM)     # its own session: exact process group
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                try:
                    self.sig_fn(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.proc.wait(5)
            self.log(event='unload', pid=pid, reason=reason)
            self.restore_clock()
            try:
                (self.state / 'backend.json').unlink()
            except OSError:
                pass

    # -- prompt precache
    def slot_name(self, key: str) -> str:
        return key[:20] + '.bin'

    def save_index(self) -> None:
        try:
            (self.prefix_dir / 'index.json').write_text(json.dumps(self.index, sort_keys=True, indent=1))
        except OSError:
            pass

    def backend_post(self, path: str, body: dict, timeout: float = 30) -> dict:
        c = http.client.HTTPConnection('127.0.0.1', self.backend_port, timeout=timeout)
        try:
            c.request('POST', path, json.dumps(body), {'Content-Type': 'application/json'})
            r = c.getresponse()
            data = r.read()
            if r.status >= 300:
                raise OSError(f'{path} -> {r.status} {data[:200]!r}')
            return json.loads(data or b'{}')
        finally:
            c.close()

    def observe(self, spec: dict, key: str) -> None:
        """A real request carried this prefix: remember it (spec on disk, most recent = current), keep the last 3."""
        with self.index_lock:
            spec_path = self.prefix_dir / (key[:20] + '.json')
            if not spec_path.exists():
                try:
                    spec_path.write_text(json.dumps(spec, ensure_ascii=False))
                except OSError:
                    return
            keys = self.index.setdefault('keys', {})
            ent = keys.setdefault(key, {'slot': False, 'chars': len(json.dumps(spec)), 'first_seen': round(time.time())})
            ent['seen'] = round(time.time())
            self.index['current'] = key
            for old in sorted(keys, key=lambda k: keys[k].get('seen', 0))[:-KEEP_PREFIXES]:
                for f in (self.slot_dir / self.slot_name(old), self.prefix_dir / (old[:20] + '.json')):
                    try:
                        f.unlink()
                    except OSError:
                        pass
                keys.pop(old, None)
                self.log(event='prefix_pruned', key=old[:12])
            self.save_index()

    def cacheable(self, spec: dict) -> bool:
        """A prefix must leave room in the context: ~3 chars per token, at most 60 % of -c."""
        ctx = int(argv_value(self.argv, '-c') or 8192)
        return len(json.dumps(spec)) / 3 <= ctx * MAX_PREFIX_FRAC

    def has_slot(self, key: str | None) -> bool:
        ent = self.index.get('keys', {}).get(key or '')
        return bool(ent and ent.get('slot') and (self.slot_dir / self.slot_name(key)).exists())

    def restore_slot(self, want_key: str | None) -> None:
        """Right after a load: put the saved prefix KV state back (the request is relayed afterwards)."""
        if not self.precache:
            return
        key = want_key if want_key and want_key in self.index.get('keys', {}) else (
            None if want_key else self.index.get('current'))
        if not self.has_slot(key):
            return
        t0 = time.monotonic()
        try:
            r = self.backend_post('/slots/0?action=restore', {'filename': self.slot_name(key)}, timeout=60)
            self.dirty = False
            self.log(event='slot_restore', key=key[:12], ms=round((time.monotonic() - t0) * 1000),
                     n_restored=r.get('n_restored'))
        except Exception as e:  # noqa: BLE001
            self.index['keys'][key]['slot'] = False
            self.save_index()
            self.log(event='slot_restore_failed', key=key[:12], error=str(e)[:200])

    def save_slot(self, key: str) -> None:
        t0 = time.monotonic()
        r = self.backend_post('/slots/0?action=save', {'filename': self.slot_name(key)}, timeout=120)
        with self.index_lock:
            ent = self.index['keys'].get(key)
            if ent is not None:
                ent['slot'] = True
                ent['n_saved'] = r.get('n_saved')
                ent['saved_at'] = round(time.time())
                self.save_index()
        self.log(event='slot_save', key=key[:12], ms=round((time.monotonic() - t0) * 1000), n_saved=r.get('n_saved'),
                 bytes=r.get('n_written'))

    def cancel_warm(self, except_key: str | None = None) -> None:
        w = self.warming
        if w and w[0] != except_key:
            try:
                w[1].sock.close() if w[1].sock else None
            except OSError:
                pass
            self.log(event='warm_cancelled', key=w[0][:12], by=(except_key or '')[:12])

    def busy(self, delta: int) -> None:
        """Count in-flight work and keep the autosleep inhibit file present while there is any."""
        with self.count_lock:
            self.active += delta
            working = self.active > 0
            try:
                if working:
                    self.inhibit_path.parent.mkdir(parents=True, exist_ok=True)
                    self.inhibit_path.write_text(str(AUTOSLEEP_INHIBIT_TTL_S))   # also refreshes the TTL clock
                else:
                    self.inhibit_path.unlink(missing_ok=True)
            except OSError:
                pass

    def warm(self, key: str) -> None:
        """Background: make the llama-server slot hold exactly this prefix, then save it. Best effort."""
        if not self.precache or not self.warm_lock.acquire(blocking=False):
            return
        self.busy(+1)
        t0 = time.monotonic()
        try:
            if self.has_slot(key) or self.hold.exists():
                return
            spec = json.loads((self.prefix_dir / (key[:20] + '.json')).read_text())
            if not self.ensure_backend(key):
                return
            if self.has_slot(key):          # restored by the load itself
                return
            self.log(event='warm_start', key=key[:12])
            c = http.client.HTTPConnection('127.0.0.1', self.backend_port, timeout=WARM_TIMEOUT_S)
            self.warming = (key, c)
            try:
                c.request('POST', '/v1/chat/completions', json.dumps(warm_body(spec, self.warm_n_predict)),
                          {'Content-Type': 'application/json'})
                r = c.getresponse()
                data = r.read()
            finally:
                self.warming = None
                c.close()
            if r.status != 200:
                raise OSError(f'warm -> {r.status} {data[:200]!r}')
            try:
                timings = json.loads(data).get('timings', {})
            except ValueError:
                timings = {}
            self.log(event='warm_done', key=key[:12], s=round(time.monotonic() - t0, 1),
                     prompt_n=timings.get('prompt_n'), cache_n=timings.get('cache_n'),
                     prompt_ms=timings.get('prompt_ms'))
            self.save_slot(key)
        except Exception as e:  # noqa: BLE001
            self.warm_failed[key] = time.time()
            self.log(event='warm_failed', key=key[:12], error=str(e)[:200])
        finally:
            self.busy(-1)
            self.last_use = self.clock()
            self.warm_lock.release()

    def rearm(self, key: str, force: bool = False) -> None:
        """Quiet period after a turn, slot already saved: put the bare-prefix state back (0.1 s).

        Measured 2026-10-12 on the phone: after a turn the live slot holds the whole conversation and the
        context checkpoint that sat at the prefix boundary has been consumed, so the NEXT turn (whose user
        wrapper differs from the start) cannot roll back to the prefix and re-prefills ALL ~5.4k tokens (300 s).
        Restoring the saved slot puts the prefix state and its checkpoints back, so that next turn costs ~85 s."""
        if (self.active and not force) or not self.running() or self.hold.exists():
            return
        t0 = time.monotonic()
        try:
            self.backend_post('/slots/0?action=restore', {'filename': self.slot_name(key)}, timeout=60)
            self.dirty = False
            self.log(event='slot_rearm', key=key[:12], ms=round((time.monotonic() - t0) * 1000))
        except Exception as e:  # noqa: BLE001
            self.log(event='slot_rearm_failed', key=key[:12], error=str(e)[:200])

    def warm_later(self, key: str) -> None:
        """Warming rolls the slot back to the bare prefix, which would throw away the conversation tail the
        NEXT request of the same turn (tool result follow-up) wants to reuse. So wait until things went quiet."""
        if not (self.precache and not self.has_slot(key) and time.time() - self.warm_failed.get(key, 0) > 600):
            return
        with self.index_lock:
            if self.armer_for == key:      # a quiet-period thread for this key is already waiting
                return
            self.armer_for = key

        def later():
            stamp = self.last_use
            deadline = self.clock() + 3600
            while self.clock() < deadline:
                time.sleep(min(2.0, max(0.05, WARM_QUIET_S / 4)))
                if self.last_use != stamp or self.active:
                    stamp = self.last_use      # still busy: restart the quiet period
                    continue
                if self.clock() - stamp >= WARM_QUIET_S:
                    break
            else:
                return
            self.armer_for = None
            if self.index.get('current') != key:
                return
            if not self.has_slot(key):
                self.warm(key)

        def run():
            try:
                later()
            finally:
                self.armer_for = None
        threading.Thread(target=run, daemon=True).start()

    def idle_loop(self, stop: threading.Event) -> None:
        while not stop.wait(5):
            if self.running() and self.active == 0 and self.clock() - self.last_use >= self.idle_s:
                self.unload('idle')
            elif not self.running() and self.saved_mid_max is not None:
                self.restore_clock()      # the server exited on its own (guardian, crash)

    # -- connections
    def handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30)
            head = b''
            while b'\r\n\r\n' not in head and len(head) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            line = head.split(b'\r\n', 1)[0].decode('latin-1', 'replace').split(' ')
            method, path = (line + ['', ''])[:2]
            path = path.split('?', 1)[0]
            if path.startswith('/_s22/'):
                if method == 'POST' and path == '/_s22/abort':
                    n = self.abort_all('external')
                    self.log(event='abort_all', n=n)
                    conn.sendall(http_response('200 OK', json.dumps({'ok': True, 'aborted': n}).encode()))
                elif method == 'POST' and path == '/_s22/unload':
                    # 2026-11-04, for tools/model-bench/s22-llm-bench.py: free the memory now (a busy local
                    # default model never reaches the idle unload). Only when nothing is in flight; with the
                    # /run/s22-hold/llama hold in place the next request gets 503 instead of a reload.
                    with self.count_lock:
                        busy = self.active
                    if not busy:
                        self.unload('external')
                    self.log(event='unload_request', done=not busy, active=busy)
                    conn.sendall(http_response('200 OK', json.dumps(
                        {'ok': not busy, 'active': busy, 'loaded': self.running()}).encode()))
                elif path == '/_s22/status':
                    conn.sendall(http_response('200 OK', json.dumps(self.status()).encode()))
                else:
                    conn.sendall(http_response('404 Not Found', b'{"error":"unknown"}'))
                return
            probe = method == 'GET' and path in CACHED
            def cached_probe() -> None:
                body = self.cache.get(path) or (b'{"status":"ok"}' if path == '/health' else None)
                if body is None:
                    conn.sendall(http_response('503 Service Unavailable', b'{"error":"not loaded"}'))
                else:
                    conn.sendall(http_response('200 OK', body))
            if probe and (self.guard.paused or not (self.running() and self.backend_healthy(0.5))):
                cached_probe()                  # unloaded, or SIGSTOPped by the thermal guard: never touch the backend
                return
            if probe:       # loaded: answer from the backend, but a probe is not "use" (keeps idle timer)
                pinfo: dict = {}
                self.relay(conn, head, count=False, info=pinfo, read_timeout=2.0)
                if not pinfo.get('sent'):       # a SIGSTOP landed mid-probe: answer from the cache
                    try:
                        cached_probe()
                    except OSError:
                        pass
                return
            spec = key = None
            last_role = ''
            self.last_user = ''
            lean = self.lean()
            if lean and method == 'POST' and path in WARM_PATHS:
                head, j = self.read_json(conn, head)
                if isinstance(j, dict) and j.get('n_predict') == 0 and not j.get('stream'):
                    # OpenUnum's prefix prewarm: the lean prompt never uses that prefix, and on this CPU it
                    # costs ~3 min of single-slot prefill in front of the owner's turn
                    self.log(event='prewarm_skipped', chars=len(json.dumps(j.get('prompt', ''))))
                    conn.sendall(http_response('200 OK', json.dumps(
                        {'content': '', 'tokens': [], 'stop': True, 'tokens_evaluated': 0,
                         'skipped_by': 's22-llama-ondemand lean'}).encode()))
                    return
            if (self.precache or lean) and method == 'POST' and path in CHAT_PATHS:
                head, spec, last_role = self.read_body(conn, head, lean=lean)
                if not self.precache:
                    spec = None
                if spec is not None and not self.cacheable(spec):
                    self.log(event='prefix_too_big', chars=len(json.dumps(spec)))
                    spec = None
                if spec is not None:
                    key = prefix_key(spec, self.tag)
                    self.cancel_warm(except_key=key)
            gen = method == 'POST' and path in GEN_PATHS
            rkey = retry_key(head) if gen else None
            n_fail = self.budget_count(rkey)
            if n_fail >= self.retry_max > 0:
                self.log(event='retry_budget', key=rkey, failures=n_fail, user=self.last_user)
                conn.sendall(http_response('503 Service Unavailable', json.dumps({'error': {
                    'type': 'retry_budget', 'message': 's22-llama-ondemand: this request already failed %d times in '
                    'the last %d min on the phone CPU model (time limit); not retrying it' % (
                        n_fail, self.retry_window_s // 60)}}).encode()))
                return
            if gen and self.guard.refuse():
                conn.sendall(http_response('503 Service Unavailable', THERMAL_BODY))
                return
            self.busy(+1)
            self.last_use = self.clock()
            if gen:
                self.guard.pace_wait()
            t_req = self.clock()
            info: dict = {}
            try:
                if gen and self.guard.refuse():              # a THERMAL-STOP came while this request was pacing
                    conn.sendall(http_response('503 Service Unavailable', THERMAL_BODY))
                    return
                if not self.ensure_backend(key):
                    if self.guard.hot_hold:
                        conn.sendall(http_response('503 Service Unavailable', THERMAL_BODY))
                        return
                    msg = b'{"error":"local model held by s22-guardian (thermal/memory)"}' if self.hold.exists() \
                        else b'{"error":"local model failed to load"}'
                    conn.sendall(http_response('503 Service Unavailable', msg))
                    return
                if key and last_role == 'user' and self.dirty and self.has_slot(key):
                    # New turn (not a tool-result continuation) and the slot was used by something else since the
                    # prefix state was last put in place: put it back (0.1 s). Measured: OpenUnum fires small side
                    # requests after every turn that wipe the cache; without this the next turn re-prefills 5.4k tokens.
                    self.rearm(key, force=True)
                if self.precache and method == 'POST':
                    self.dirty = True         # any generation request (chat or not) replaces the slot's cache
                    if not key:
                        self.log(event='other_post', path=path, bytes=len(head))
                limits = None
                if gen:
                    limits = (self.first_s if STREAM_RE.search(head.partition(b'\r\n\r\n')[2][:65536] + head[-4096:])
                              else 0, self.max_s)
                epoch0 = self.guard.epoch
                first = self.relay(conn, head, limits=limits, info=info, rkey=rkey)
                if info.get('aborted') == 'thermal':
                    self.log(event='request_abort', reason='thermal', after_s=info.get('after_s'), sent=info.get('sent'))
                elif info.get('aborted') and (self.guard.epoch != epoch0 or self.guard.paused):
                    # the guard paused the backend during this request: not the request's fault, no retry charge
                    self.log(event='request_abort', reason=info['aborted'], after_s=info.get('after_s'),
                             sent=info.get('sent'), paused_during=True)
                elif info.get('aborted'):
                    self.budget_record(rkey, failed=True)
                    self.log(event='request_abort', reason=info['aborted'], after_s=info.get('after_s'), key=rkey,
                             user=self.last_user, sent=info.get('sent'), failures=self.budget_count(rkey))
                    threading.Thread(target=self.check_stuck, daemon=True).start()
                elif gen and first is not None:
                    self.budget_record(rkey, failed=False)
                if key:
                    self.log(event='request', key=key[:12], slot=self.has_slot(key), n_tools=len(spec['tools']),
                             user=self.last_user, 
                             ttft_s=None if first is None else round(first - t_req, 2),
                             total_s=round(self.clock() - t_req, 2), **backend_timings(info.get('tail', b'')))
            finally:
                self.busy(-1)
                self.last_use = self.clock()
            if key:
                self.observe(spec, key)
                self.warm_later(key)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def dump_user(self, j: dict) -> None:
        """Diagnostic: keep the first non-system turn of the last two big requests (what is NOT in the stable prefix)."""
        try:
            msgs = j.get('messages') or []
            rest = [m for m in msgs if not (isinstance(m, dict) and m.get('role') in ('system', 'developer'))]
            if rest and len(json.dumps(msgs)) > MIN_PREFIX_CHARS:
                d = self.state / 'last-user'
                d.mkdir(exist_ok=True)
                p1, p0 = d / 'last.json', d / 'prev.json'
                if p1.exists():
                    p1.replace(p0)
                p1.write_text(json.dumps(rest, ensure_ascii=False))
        except OSError:
            pass

    def log_shape(self, j: dict, **extra) -> None:
        """Diagnostic: where a chat request's size goes (chars ~ 3 per token)."""
        try:
            msgs = [m for m in (j.get('messages') or []) if isinstance(m, dict)]
            sys_c = sum(len(json.dumps(m.get('content'))) for m in msgs if m.get('role') in ('system', 'developer'))
            tools = j.get('tools') or []
            self.log(event='request_shape', n_msgs=len(msgs), system_chars=sys_c,
                     history_chars=sum(len(json.dumps(m.get('content'))) for m in msgs) - sys_c,
                     n_tools=len(tools), tools_chars=len(json.dumps(tools)),
                     tools=sorted(str((t.get('function') or {}).get('name')) for t in tools if isinstance(t, dict))[:40],
                     max_tokens=j.get('max_tokens'), temperature=j.get('temperature'), lean='orig_bytes' in extra,
                     **extra)
        except (TypeError, AttributeError, ValueError):
            pass

    def lean(self) -> bool:
        return self.lean_default and not (self.state / 'lean-off').exists()

    def read_json(self, conn: socket.socket, head: bytes) -> tuple[bytes, dict | None]:
        """Complete a Content-Length request; returns (bytes to relay, parsed JSON or None)."""
        try:
            hdr, _, rest = head.partition(b'\r\n\r\n')
            n = None
            for ln in hdr.split(b'\r\n')[1:]:
                k, _, v = ln.partition(b':')
                if k.strip().lower() == b'content-length':
                    n = int(v.strip())
                elif k.strip().lower() == b'transfer-encoding':
                    return head, None
            if n is None or n > MAX_BODY:
                return head, None
            body = rest
            while len(body) < n:
                chunk = conn.recv(min(65536, n - len(body)))
                if not chunk:
                    break
                body += chunk
            head = hdr + b'\r\n\r\n' + body
            if len(body) != n:
                return head, None
            return head, json.loads(body)
        except (ValueError, OSError):
            return head, None

    def read_body(self, conn: socket.socket, head: bytes, lean: bool = False) -> tuple[bytes, dict | None, str]:
        """Complete the request (Content-Length body) so its prefix can be learned; returns (bytes to relay, spec).
        With lean, the relayed body is the lean rewrite (and the prefix is learned from it)."""
        try:
            hdr, _, rest = head.partition(b'\r\n\r\n')
            n = None
            for ln in hdr.split(b'\r\n')[1:]:
                k, _, v = ln.partition(b':')
                if k.strip().lower() == b'content-length':
                    n = int(v.strip())
                elif k.strip().lower() == b'transfer-encoding':
                    return head, None, ''
            if n is None or n > MAX_BODY:
                return head, None, ''
            body = rest
            while len(body) < n:
                chunk = conn.recv(min(65536, n - len(body)))
                if not chunk:
                    break
                body += chunk
            head = hdr + b'\r\n\r\n' + body
            if len(body) != n:
                return head, None, ''
            j = json.loads(body)
            self.dump_user(j)
            if lean and wants_lean(j):
                orig = len(body)
                j = lean_request(j, window=WINDOW)
                body = json.dumps(j, ensure_ascii=False).encode()
                head = set_body(head, body)
                self.log_shape(j, orig_bytes=orig)
            else:
                self.log_shape(j)
            for m in reversed(j.get('messages') or []):
                if isinstance(m, dict) and m.get('role') == 'user':
                    self.last_user = str(m.get('content'))[:60]
                    break
            msgs = j.get('messages')
            role = str(msgs[-1].get('role')) if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict) else ''
            return head, extract_prefix(j), role
        except (ValueError, OSError, AttributeError, TypeError):
            return head, None, ''

    def relay(self, client: socket.socket, head: bytes, count: bool = True, limits: tuple | None = None,
              info: dict | None = None, rkey: str | None = None, read_timeout: float | None = None) -> float | None:
        """Relay one request. limits = (first_output_s or 0, max_wall_s or 0): over a limit the client gets
        a 504 (or, mid-stream, a cut connection) and the backend connection is closed (llama.cpp cancels)."""
        up = socket.create_connection(('127.0.0.1', self.backend_port), timeout=10)
        up.settimeout(read_timeout)
        client.settimeout(None)
        up.sendall(force_close(head))
        info = {} if info is None else info

        first: list[float] = []
        content_first: list[float] = []
        send_lock = threading.Lock()
        rf = SSEReframer() if count and any(cut_notice_texts()) and request_wants_stream(head) else None
        done = threading.Event()
        t0 = self.clock()

        def abort(reason: str) -> None:
            with send_lock:
                if info.get('aborted') or done.is_set():
                    return
                el = self.clock() - t0
                info.update(aborted=reason, after_s=round(el, 1), sent=bool(info.get('sent')))
                ending = rf.cut_ending(head.partition(b'\r\n\r\n')[2]) if (rf and reason == 'thermal' and info.get('sent')) else None
                if ending:
                    # a streamed answer was cut for heat: end it as a valid chunked SSE body with a spoken notice
                    try:
                        client.sendall(ending[0])
                        self.log(event='CUT-NOTICE', lang=ending[1], sent_bytes=info.get('sent_bytes', 0),
                                 streamed_chars=len(rf.text))
                    except OSError:
                        pass
                elif not info.get('sent') and reason == 'thermal':
                    try:
                        client.sendall(http_response('503 Service Unavailable', THERMAL_BODY))
                    except OSError:
                        pass
                elif not info.get('sent'):
                    msg = ('s22-llama-ondemand: local model request stopped after %.0f s (%s); the phone CPU model '
                           'is too slow for this request' % (el, reason))
                    try:
                        client.sendall(http_response('504 Gateway Timeout', json.dumps(
                            {'error': {'type': 'timeout', 'message': msg}}).encode()))
                    except OSError:
                        pass
                for sock in (up, client):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        rid = None
        if limits:
            with self.inflight_lock:
                self.rid_seq += 1
                rid = '%d-%d' % (os.getpid(), self.rid_seq)
                self.inflight[rid] = {'t0': time.time(), 'key': rkey, 'limits': list(limits), 'abort': abort}
            self.save_inflight()
            first_s, max_s = limits

            pause0 = self.guard.paused_seconds()

            def watchdog():
                while not done.wait(0.5):
                    el = self.clock() - t0 - (self.guard.paused_seconds() - pause0)   # time paused does not count
                    if max_s and el > max_s:
                        abort('max_wall')
                        return
                    if first_s and not content_first and el > first_s:
                        abort('no_first_output')
                        return
            threading.Thread(target=watchdog, daemon=True).start()

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        if src is up and rf:
                            with send_lock:
                                tail = rf.eof_flush() if not info.get('aborted') else b''
                                if tail:
                                    info['sent'] = True
                                    dst.sendall(tail)
                        break
                    if src is up:
                        info['tail'] = (info.get('tail', b'') + data)[-8192:]     # for backend_timings()
                        if not first:
                            first.append(self.clock())
                        if len(content_first) < 1 and CONTENT_RE.search(data):
                            content_first.append(self.clock())
                        with send_lock:
                            if info.get('aborted'):
                                break
                            out = rf.feed(data) if rf else data
                            if out:
                                info['sent'] = True
                                info['sent_bytes'] = info.get('sent_bytes', 0) + len(out)
                                dst.sendall(out)
                    else:
                        dst.sendall(data)
                    if count:
                        self.last_use = self.clock()
            except OSError:
                pass
            finally:
                try:
                    # Client gone (HTTP clients never half-close): close the backend connection
                    # fully so llama-server cancels the task. A half-close left an abandoned
                    # 8-10k-token prefill running for 10+ minutes (2026-10-22).
                    dst.shutdown(socket.SHUT_RDWR if src is client else socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(client, up), daemon=True)
        t.start()
        pump(up, client)
        done.set()
        t.join(5 if read_timeout is None else 0.2)
        up.close()
        if rid:
            with self.inflight_lock:
                self.inflight.pop(rid, None)
            self.save_inflight()
        return (content_first[0] if content_first else (first[0] if first else None))

    def warm_on_start(self) -> None:
        """Optional (--warm-on-start): after boot, bring the current prefix's slot back (or build it)."""
        key = self.index.get('current')
        if not (self.precache and key):
            return
        if self.has_slot(key):
            self.ensure_backend(key)
            self.last_use = self.clock()       # the idle unload still applies
        else:
            self.warm(key)

    def serve(self, listen=LISTEN, warm_start: bool = False) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(listen)
        srv.listen(32)
        stop = threading.Event()
        reaped = self.reap_previous()
        threading.Thread(target=self.idle_loop, args=(stop,), daemon=True).start()
        if self.guard.enabled:
            threading.Thread(target=self.guard.loop, args=(stop,), daemon=True).start()
        self.log(event='start', pid=os.getpid(), idle_s=self.idle_s, argv=self.argv, precache=self.precache,
                 limits=self.status()['limits'], reaped=reaped,
                 guard=self.status()['guard'])
        if warm_start:
            threading.Thread(target=self.warm_on_start, daemon=True).start()

        def bye(*_):
            stop.set()
            t = threading.Timer(18, os._exit, args=(0,))      # hard deadline whatever happens below
            t.daemon = True
            t.start()
            self.emergency_stop()
            os._exit(0)
        signal.signal(signal.SIGTERM, bye)
        signal.signal(signal.SIGINT, bye)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', nargs='?', default='serve', choices=['serve', 'status'])
    ap.add_argument('--warm-on-start', action='store_true',
                    default=os.environ.get('S22_LLAMA_WARM_ON_START') == '1',
                    help='after boot restore (or build) the current prefix slot; the idle unload still applies')
    ap.add_argument('--idle-s', type=float, default=float(os.environ.get('S22_LLAMA_IDLE_S', 600)))
    # test instance (fault injection on other ports; never touches the real :8090/:8091 or the CPU clock cap)
    # env defaults (S22_LLAMA_PORT, _BACKEND_PORT, _BACKEND_ARGV, _STATE) so a side instance needs no flags
    ap.add_argument('--port', type=int, default=int(os.environ.get('S22_LLAMA_PORT', LISTEN[1])))
    ap.add_argument('--backend-port', type=int, default=int(os.environ.get('S22_LLAMA_BACKEND_PORT', BACKEND_PORT)))
    ap.add_argument('--backend-argv', default=os.environ.get('S22_LLAMA_BACKEND_ARGV') or None,
                    help='JSON list: backend command (default: keepalive llama_backend)')
    ap.add_argument('--state', default=os.environ.get('S22_LLAMA_STATE', str(STATE)))
    ap.add_argument('--first-s', type=float)
    ap.add_argument('--max-s', type=float)
    a = ap.parse_args(argv)
    if a.cmd == 'status':
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{BACKEND_PORT}/health', timeout=2) as r:
                loaded = r.status < 500
        except Exception:  # noqa: BLE001
            loaded = False
        print(json.dumps({'loaded': loaded, 'held': HOLD.exists()}))
        return 0
    test = a.port != LISTEN[1]
    lock = LOCK if not test else Path(a.state) / 'proxy.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('already running', file=sys.stderr)
        return 1
    if test and (a.backend_port == BACKEND_PORT or not a.backend_argv or Path(a.state) == STATE):
        print('a test instance needs its own --backend-port, --backend-argv and --state', file=sys.stderr)
        return 2
    kw = {}
    if test:
        # S22_LLAMA_CPUS=4 pins the side backend; S22_LLAMA_MID_CAP=1 applies the production mid-cluster clock cap
        cpus = {int(c) for c in os.environ.get('S22_LLAMA_CPUS', '').split(',') if c.strip().isdigit()}
        kw = dict(argv=[str(x) for x in json.loads(a.backend_argv)], backend_port=a.backend_port,
                  state=Path(a.state), preexec=pin_cpus_fn(cpus) if cpus else None, hold=Path(a.state) / 'hold')
        if os.environ.get('S22_LLAMA_MID_CAP') != '1':
            kw['mid_cap'] = None
    od = OnDemand(idle_s=a.idle_s, first_s=a.first_s, max_s=a.max_s, **kw)
    if test:
        od.inhibit_path = Path(a.state) / 'autosleep-inhibit'      # never touch production's inhibit file
    od.serve(listen=(LISTEN[0], a.port), warm_start=a.warm_on_start and not test)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
