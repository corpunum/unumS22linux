#!/usr/bin/env python3
"""Host-only tests for s22-llama-ondemand with a fake llama-server.
Run: python3 tools/hardware/test_s22_llama_ondemand.py"""
import importlib.machinery
import importlib.util
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request
from pathlib import Path

os.environ['S22_LLAMA_GUARD'] = '0'     # the real thermal zones must not pace the other tests; ThermalGuardTest builds its own
HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader('s22_llama_ondemand', str(HERE / 's22-llama-ondemand.py'))
spec = importlib.util.spec_from_loader('s22_llama_ondemand', loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
mod.WARM_QUIET_S = 0.4
mod.LEAN_DEFAULT = False      # the lean rewrite has its own tests (LeanTest)

FAKE = r'''
import http.server, json, sys, time
port = int(sys.argv[sys.argv.index('--port') + 1])
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = {'/health': b'{"status":"ok"}', '/v1/models': b'{"models":[{"name":"fake"}]}'}.get(self.path)
        self.send_response(200 if body else 404); self.send_header('Content-Length', str(len(body or b'')))
        self.end_headers(); self.wfile.write(body or b'')
    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0)); self.rfile.read(n)
        self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
        for i in range(3):
            self.wfile.write(f'data: {{"tok": {i}}}\n\n'.encode()); self.wfile.flush(); time.sleep(0.05)
        self.wfile.write(b'data: [DONE]\n\n')
time.sleep(0.3)   # simulated model load
http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
'''


def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p


class OnDemandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / 'fake.py').write_text(FAKE)
        self.bport, self.fport = free_port(), free_port()
        self.hold = d / 'hold'
        self.maxfreq = d / 'scaling_max_freq'
        self.maxfreq.write_text('2515000\n')
        self.od = mod.OnDemand(idle_s=1.0, argv=[sys.executable, str(d / 'fake.py'), '--port', str(self.bport)],
                               backend_port=self.bport, hold=self.hold, state=d / 'state', start_timeout_s=10,
                               mid_cap=(self.maxfreq, 1800000))
        self.inhibit = d / 'inhibit.d' / 'llama-ondemand'
        self.od.inhibit_path = self.inhibit
        threading.Thread(target=self._serve, daemon=True).start()
        for _ in range(50):
            try:
                socket.create_connection(('127.0.0.1', self.fport), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    def _serve(self):
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('127.0.0.1', self.fport)); srv.listen(8)
        self.srv = srv
        stop = threading.Event()
        threading.Thread(target=self.od.idle_loop, args=(stop,), daemon=True).start()
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=self.od.handle, args=(c,), daemon=True).start()

    def tearDown(self):
        self.od.unload('test')
        self.srv.close()
        self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.fport}{path}', timeout=10) as r:
            return r.status, r.read()

    def post(self):
        req = urllib.request.Request(f'http://127.0.0.1:{self.fport}/v1/chat/completions', data=b'{"x":1}',
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()

    def test_inhibit_file_exists_only_while_work_is_in_flight(self):
        self.od.busy(+1)
        self.assertEqual(self.inhibit.read_text(), str(mod.AUTOSLEEP_INHIBIT_TTL_S))
        self.od.busy(+1)
        self.od.busy(-1)
        self.assertTrue(self.inhibit.exists())          # one job still running
        self.od.busy(-1)
        self.assertFalse(self.inhibit.exists())

    def test_request_holds_the_autosleep_inhibit_then_drops_it(self):
        seen = []
        done = threading.Event()

        def watch():
            while not done.is_set():
                seen.append(self.inhibit.exists())
                time.sleep(0.01)
        threading.Thread(target=watch, daemon=True).start()
        st, _ = self.post()
        done.set()
        self.assertEqual(st, 200)
        self.assertIn(True, seen)                         # present while the request ran
        for _ in range(100):                              # the handler's finally runs just after the reply
            if not self.inhibit.exists():
                break
            time.sleep(0.02)
        self.assertFalse(self.inhibit.exists())           # gone once it finished

    def test_probe_does_not_load(self):
        st, body = self.get('/health')
        self.assertEqual((st, json.loads(body)['status']), (200, 'ok'))
        self.assertFalse(self.od.running())
        self.assertEqual(self.od.loads, 0)

    def test_request_loads_streams_then_idle_unloads(self):
        st, body = self.post()
        self.assertEqual(st, 200)
        self.assertIn(b'data: [DONE]', body)
        self.assertEqual(body.count(b'"tok"'), 3)
        self.assertTrue(self.od.running())
        self.assertEqual(self.od.loads, 1)
        # cached probes now come from the real backend copy
        self.assertIn('/v1/models', self.od.cache)
        self.post()
        self.assertEqual(self.od.loads, 1)            # warm: no second load
        # Probes while loaded must not keep it loaded. Wait on the condition with a deadline (not a
        # fixed number of sleeps): under CPU load the idle unload can land later. A probe that races
        # the unload itself may see the connection closed; that is tolerated, the deadline is not.
        deadline = time.monotonic() + 15
        while self.od.running() and time.monotonic() < deadline:
            try:
                self.get('/health')
            except (http.client.RemoteDisconnected, ConnectionResetError, urllib.error.URLError):
                pass
            time.sleep(0.2)
        self.assertFalse(self.od.running())
        st, _ = self.get('/health')                     # a probe after the unload is answered normally
        self.assertEqual(st, 200)
        st, body = self.get('/v1/models')               # served from cache while unloaded
        self.assertIn(b'fake', body)
        self.assertFalse(self.od.running())

    def test_hold_blocks_loading(self):
        self.hold.write_text('s22-guardian\n')
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.post()
        self.assertEqual(e.exception.code, 503)
        self.assertFalse(self.od.running())

    def test_backend_argv_rewrites_port(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'c.json'
            p.write_text(json.dumps({'service_defs': {'llama_backend': {'argv': ['x', '--port', '8090']}}}))
            self.assertEqual(mod.backend_argv(p), ['x', '--port', str(mod.BACKEND_PORT), '-np', str(mod.SLOTS),
                                                   '--slot-save-path', mod.SLOT_ARG, '--cache-reuse', '256'])
            self.assertIn('--port', mod.backend_argv(Path(d) / 'missing.json'))


    # -- cool profile
    def test_clock_capped_while_loaded_and_restored_on_unload(self):
        self.assertTrue(self.od.ensure_backend())
        self.assertEqual(self.maxfreq.read_text().strip(), '1800000')
        self.od.unload('test')
        self.assertEqual(self.maxfreq.read_text().strip(), '2515000')

    def test_clock_restored_when_server_dies_on_its_own(self):
        self.assertTrue(self.od.ensure_backend())
        self.od.proc.kill(); self.od.proc.wait(5)
        for _ in range(40):          # idle loop polls every 5 s; call the restore path directly
            if self.maxfreq.read_text().strip() == '2515000':
                break
            self.od.unload('dead')
        self.assertEqual(self.maxfreq.read_text().strip(), '2515000')

    def test_backend_argv_forces_two_threads(self):
        argv = mod.backend_argv(Path('/nonexistent'))      # DEFAULT_ARGV carries -t 4
        self.assertEqual(argv[argv.index('-t') + 1], '2')

    def test_unload_endpoint_frees_the_model_and_the_hold_blocks_a_reload(self):
        self.assertTrue(self.od.ensure_backend())
        a, b = socket.socketpair()
        a.sendall(b'POST /_s22/unload HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n')
        self.od.handle(b)
        self.assertIn(b'"ok": true', a.recv(4096))
        a.close()
        self.assertFalse(self.od.running())
        self.assertEqual(self.maxfreq.read_text().strip(), '2515000')      # clock cap restored
        self.hold.write_text('s22-llm-bench 1\n')
        self.assertFalse(self.od.ensure_backend())                          # held: no reload

    def test_backend_timings_from_the_last_chunk(self):
        tail = (b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
                b'data: {"choices":[],"timings":{"cache_n":120,"prompt_n":1534,"prompt_ms":61234.5,'
                b'"predicted_n":96,"predicted_per_second":10.42}}\n\ndata: [DONE]\n\n')
        self.assertEqual(mod.backend_timings(tail), {'cache_n': 120, 'prompt_n': 1534, 'prompt_ms': 61234.5,
                                                     'predicted_n': 96, 'predicted_per_second': 10.4})
        self.assertEqual(mod.backend_timings(b''), {})
        self.assertEqual(mod.backend_timings(b'"prompt_n":3 "prompt_n":7')['prompt_n'], 7)

    # -- prefill threads (-tb), 2026-11-04
    def test_threads_batch_knob_is_read_at_every_load(self):
        def cmdline():
            return Path(f'/proc/{self.od.proc.pid}/cmdline').read_bytes().split(b'\0')
        self.od.state.mkdir(parents=True, exist_ok=True)
        (self.od.state / mod.THREADS_BATCH_FILE).write_text('3\n')
        self.assertTrue(self.od.ensure_backend())
        argv = cmdline()
        self.assertEqual(argv[argv.index(b'-tb') + 1], b'3')
        self.od.unload('test')
        (self.od.state / mod.THREADS_BATCH_FILE).write_text('2')       # = COOL_THREADS: nothing to add
        self.assertTrue(self.od.ensure_backend())
        self.assertNotIn(b'-tb', cmdline())

    def test_threads_batch_values(self):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d)
            self.assertIsNone(mod.threads_batch(st))                     # no file, no env: off
            for raw, want in (('3', '3'), (' 1 ', '1'), ('2', None), ('4', None), ('0', None), ('x', None)):
                (st / mod.THREADS_BATCH_FILE).write_text(raw)
                self.assertEqual(mod.threads_batch(st), want, raw)
            with mock.patch.dict(os.environ, {'S22_LLAMA_THREADS_BATCH': '3'}):
                (st / mod.THREADS_BATCH_FILE).write_text('1')
                self.assertEqual(mod.threads_batch(st), '3')            # the environment wins
        self.assertEqual(mod.with_threads_batch(['x', '-t', '2'], '3'), ['x', '-t', '2', '-tb', '3'])
        self.assertEqual(mod.with_threads_batch(['x', '-tb', '1'], '3'), ['x', '-tb', '3'])
        self.assertEqual(mod.with_threads_batch(['x'], None), ['x'])


# -- prompt precache -------------------------------------------------------------------------
FAKE_SLOTS = r'''
import http.server, json, sys, time, os
port = int(sys.argv[sys.argv.index('--port') + 1])
slots = sys.argv[sys.argv.index('--slot-save-path') + 1]
LOG = os.path.join(slots, 'calls.log')
def note(s):
    open(LOG, 'a').write(s + '\n')
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Length', str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self.reply({'status': 'ok'})
    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0)); body = json.loads(self.rfile.read(n) or b'{}')
        if self.path.startswith('/slots/0'):
            fn = os.path.join(slots, body['filename'])
            if 'action=save' in self.path:
                open(fn, 'w').write('kv'); note('save ' + body['filename']); return self.reply({'n_saved': 10, 'n_written': 2})
            if os.path.exists(fn):
                note('restore ' + body['filename']); return self.reply({'n_restored': 10})
            return self.reply({'error': 'nofile'}, 400)
        note('chat max_tokens=%s last=%s' % (body.get('max_tokens'), body['messages'][-1]['content'][:20]))
        open(os.path.join(slots, 'last-body.json'), 'w').write(json.dumps(body))
        self.reply({'choices': [{'message': {'content': 'ok'}}], 'timings': {'prompt_n': 5, 'cache_n': 0}})
http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
'''


class PrecacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / 'slots').mkdir()
        (d / 'fake.py').write_text(FAKE_SLOTS)
        self.bport, self.fport = free_port(), free_port()
        self.argv = [sys.executable, str(d / 'fake.py'), '--port', str(self.bport), '--slot-save-path', str(d / 'slots')]
        self.make()
        self.slots = d / 'slots'

    def make(self):
        d = Path(self.tmp.name)
        self.od = mod.OnDemand(idle_s=60, argv=self.argv, backend_port=self.bport, hold=d / 'hold', state=d / 'state',
                               start_timeout_s=10, mid_cap=None)

    def tearDown(self):
        self.od.unload('test'); self.tmp.cleanup()

    @staticmethod
    def body(user, extra_sys='x'):
        return {'model': 'm', 'messages': [{'role': 'system', 'content': 'S' * 5000 + extra_sys},
                                           {'role': 'user', 'content': user}],
                'tools': [{'type': 'function', 'function': {'name': 't', 'parameters': {}}}], 'stream': True}

    def request(self, body):
        a, b = socket.socketpair()
        data = json.dumps(body).encode()
        a.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n' % len(data) + data)
        t = threading.Thread(target=self.od.handle, args=(b,)); t.start()
        t.join(30)
        a.close()
        t.join(5)

    def calls(self):
        f = self.slots / 'calls.log'
        return f.read_text().splitlines() if f.exists() else []

    def wait(self, pred, secs=10):
        for _ in range(int(secs / 0.1)):
            if pred():
                return True
            time.sleep(0.1)
        return False

    def test_extract_prefix_ignores_small_prompts_and_user_turns(self):
        self.assertIsNone(mod.extract_prefix({'messages': [{'role': 'system', 'content': 'hi'}, {'role': 'user', 'content': 'x'}]}))
        a = mod.extract_prefix(self.body('what is the battery?'))
        b = mod.extract_prefix(self.body('another question'))
        self.assertEqual(a, b)
        self.assertNotEqual(mod.prefix_key(a, 'm1'), mod.prefix_key(a, 'm2'))
        self.assertNotEqual(mod.prefix_key(a, 'm1'), mod.prefix_key(mod.extract_prefix(self.body('q', 'y')), 'm1'))
        wb = mod.warm_body(a)
        self.assertEqual(wb['max_tokens'], 1)
        self.assertEqual(wb['messages'][-1], {'role': 'user', 'content': '.'})

    def test_learn_warm_save_then_restore_after_reload(self):
        self.request(self.body('what is the battery?'))
        self.assertTrue(self.wait(lambda: any(c.startswith('save ') for c in self.calls())), self.calls())
        self.assertTrue(any(c.startswith('chat max_tokens=1 last=.') for c in self.calls()))      # the warm request
        key = self.od.index['current']
        self.assertTrue(self.od.has_slot(key))
        self.assertTrue(self.wait(lambda: self.od.active == 0))
        self.od.unload('test')
        (self.slots / 'calls.log').unlink()
        self.request(self.body('second question'))
        self.assertEqual([c.split()[0] for c in self.calls()][:2], ['restore', 'chat'])          # restored BEFORE the request
        self.assertFalse(any(c.startswith('save') for c in self.calls()))                       # same prefix: no re-warm

    def test_new_turn_restores_prefix_but_tool_continuation_does_not(self):
        self.request(self.body('first'))
        self.assertTrue(self.wait(lambda: self.od.active == 0 and self.od.has_slot(self.od.index['current'])))
        restores = lambda: len([c for c in self.calls() if c.startswith('restore')])
        n = restores()
        self.request(self.body('second turn'))                    # slot was used since: prefix put back first
        self.assertEqual(restores(), n + 1)
        cont = self.body('second turn')
        cont['messages'] += [{'role': 'assistant', 'content': 'x'}, {'role': 'tool', 'content': 'y'}]
        self.request(cont)                                         # tool-result continuation: keep the live cache
        self.assertEqual(restores(), n + 1)
        self.request(self.body('third turn'))
        self.assertEqual(restores(), n + 2)

    def test_changed_prefix_rewarms_and_keeps_last_three(self):
        for i in range(5):
            self.request(self.body('q', extra_sys=f'v{i}'))
            self.assertTrue(self.wait(lambda: self.od.active == 0 and self.od.index['keys'][self.od.index['current']]['slot']))
        self.assertEqual(len(self.od.index['keys']), mod.KEEP_PREFIXES)
        self.assertEqual(len(list(self.slots.glob('*.bin'))), mod.KEEP_PREFIXES)
        self.assertEqual(len(list((self.od.prefix_dir).glob('*.json'))) - 1, mod.KEEP_PREFIXES)   # minus index.json

    def test_state_survives_proxy_restart(self):
        self.request(self.body('q'))
        self.assertTrue(self.wait(lambda: self.od.active == 0 and self.od.has_slot(self.od.index['current'])))
        key = self.od.index['current']
        self.od.unload('test')
        self.make()                                         # new proxy process, same state dir
        self.assertTrue(self.od.has_slot(key))

    def test_oversized_prefix_is_ignored(self):
        self.argv += ['-c', '1000']                          # 5000+ chars of system prompt > 60 % of 1000 tokens
        self.make()
        self.request(self.body('q'))
        self.assertEqual(self.od.index['keys'], {})
        self.assertFalse(any(c.startswith('save') for c in self.calls()))

    def test_no_precache_without_slot_arg(self):
        self.argv = self.argv[:-2]
        self.make()
        self.assertFalse(self.od.precache)


TURN = ('## Session digest (older context)\n\n**Goal:** /new\nUSER: old stuff ' + 'd' * 3000 +
        '\n<openunum_turn_context>\nSession workspace: /root/x\nskills ' + 'k' * 2500 + '\n</openunum_turn_context>\n'
        'hello there\n[OPENUNUM INTERNAL TURN DIRECTIVE]\n## CONSTRAINTS\n\n[OPENUNUM INTERNAL TURN DIRECTIVE]\nROLE MODE: EXECUTION')


def controller_body(n_old=10):
    msgs = [{'role': 'system', 'content': 'You are OpenUnum ' + 'S' * 12000}]
    for i in range(n_old):
        msgs += [{'role': 'user', 'content': f'q{i}'}, {'role': 'assistant', 'content': f'a{i} ' + 'z' * 2000}]
    msgs.append({'role': 'user', 'content': TURN})
    return {'model': 'm', 'messages': msgs, 'max_tokens': 4096, 'temperature': 0.2, 'stream': True,
            'tools': [{'type': 'function', 'function': {'name': 'web_search', 'description': 'w' * 2000, 'parameters': {}}}]}


def convo(n_turns, slide=None):
    """OpenUnum-style request after n_turns exchanges; slide=N keeps only the last N raw messages."""
    msgs = []
    for i in range(n_turns):
        msgs += [{'role': 'user', 'content': f'question {i} ' + 'q' * 300}, {'role': 'assistant', 'content': f'answer {i} ' + 'a' * 900}]
    msgs.append({'role': 'user', 'content': f'question {n_turns} ' + 'q' * 300})
    if slide:
        msgs = msgs[-slide:]
    return {'model': 'm', 'messages': [{'role': 'system', 'content': 'S' * 12000}] + msgs, 'max_tokens': 4096,
            'tools': [{'type': 'function', 'function': {'name': 'x', 'parameters': {}}}]}


def common_prefix(a, b):
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


class LeanPrefixStabilityTest(unittest.TestCase):
    def render(self, w, body):
        r = mod.lean_request(body, today='2026-11-04', window=w)
        return r, [json.dumps(m, sort_keys=True) for m in r['messages']]

    def test_history_is_append_only_until_a_block_cut(self):
        for slide in (None, 5):                          # OpenUnum growing, or sliding by itself
            w, prev, cuts = mod.LeanWindow(), None, 0
            for n in range(1, 16):
                r, cur = self.render(w, convo(n, slide))
                self.assertTrue(r['cache_prompt'])
                self.assertGreater(r['n_keep'], 0)
                self.assertLessEqual(len(cur), mod.LEAN_MAX_MSGS + 2)
                if prev is not None:
                    shared = common_prefix(prev, cur)
                    if shared < len(prev):
                        cuts += 1                         # the prefix changed: only allowed at a block cut or upstream slide
                    elif slide is None:
                        self.assertEqual(cur[:len(prev)], prev)          # strictly append-only
                prev = cur
            if slide is None:
                self.assertLessEqual(cuts, 3, 'block cuts must be rare, not every turn')

    def test_sliding_window_would_miss_every_turn_but_block_cut_does_not(self):
        stateless = [mod.lean_request(convo(n), today='d')['messages'] for n in range(8, 14)]
        misses = sum(common_prefix([json.dumps(m) for m in a], [json.dumps(m) for m in b]) < len(a)
                     for a, b in zip(stateless, stateless[1:]))
        self.assertGreaterEqual(misses, 4)                # the old behaviour
        w = mod.LeanWindow()
        rendered = [self.render(w, convo(n))[1] for n in range(8, 14)]
        misses = sum(common_prefix(a, b) < len(a) for a, b in zip(rendered, rendered[1:]))
        self.assertLessEqual(misses, 1)

    def test_a_message_keeps_its_bytes_when_it_stops_being_the_last_turn(self):
        w = mod.LeanWindow()
        big = convo(0)
        big['messages'][-1]['content'] = 'long question ' + 'w' * 1200
        _, a = self.render(w, big)
        nxt = convo(1)
        nxt['messages'][1]['content'] = big['messages'][-1]['content']
        _, b = self.render(w, nxt)
        self.assertEqual(a[1], b[1])

    def test_new_conversation_resets_and_tool_pairs_survive_the_cut(self):
        w = mod.LeanWindow()
        self.render(w, convo(9))
        body = convo(1)
        _, cur = self.render(w, body)
        self.assertEqual(len(cur), 1 + 3)
        loop = convo(8)
        loop['messages'] += [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': '1'}]}] + \
            [{'role': 'tool', 'tool_call_id': '1', 'content': 'r'}] * 3
        r, _ = self.render(mod.LeanWindow(), loop)
        self.assertNotEqual(r['messages'][1]['role'], 'tool')

    def test_backend_argv_uses_two_slots_with_the_same_context(self):
        argv = mod.backend_argv(Path('/nonexistent'))
        self.assertEqual(argv[argv.index('-np') + 1], '2')
        self.assertEqual(argv[argv.index('-c') + 1], '16384')


class LeanTest(unittest.TestCase):
    setUp, tearDown, request, calls, wait = (PrecacheTest.setUp, PrecacheTest.tearDown, PrecacheTest.request,
                                             PrecacheTest.calls, PrecacheTest.wait)

    def make(self):
        d = Path(self.tmp.name)
        self.od = mod.OnDemand(idle_s=60, argv=self.argv, backend_port=self.bport, hold=d / 'hold', state=d / 'state',
                               start_timeout_s=10, mid_cap=None, lean=True)

    def test_user_text_strips_digest_context_and_directives(self):
        self.assertEqual(mod.lean_user_text(TURN), 'hello there')
        self.assertEqual(mod.lean_user_text('plain question'), 'plain question')
        only = '[OPENUNUM INTERNAL TURN DIRECTIVE]\nThe tool result is above; answer now.'
        self.assertEqual(mod.lean_user_text(only), 'The tool result is above; answer now.')
        self.assertEqual(mod.lean_user_text('## Session digest (older context)\nUSER: x'), '')

    def test_lean_request_is_small_stable_and_keeps_tool_pairs(self):
        a = mod.lean_request(controller_body(), today='2026-10-22')
        b = mod.lean_request(controller_body(3), today='2026-10-22')
        self.assertEqual(a['messages'][0], b['messages'][0])                      # byte-stable system prompt
        self.assertEqual(a['messages'][-1], {'role': 'user', 'content': 'hello there'})
        self.assertLessEqual(len(a['messages']), mod.LEAN_KEEP_MSGS + 1)
        self.assertLess(len(json.dumps(a)), 6000)
        self.assertEqual(a['max_tokens'], mod.LEAN_MAX_TOKENS)
        self.assertEqual(a['tools'], controller_body()['tools'])
        loop = controller_body()
        loop['messages'] += [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': '1'}]}] + \
            [{'role': 'tool', 'tool_call_id': '1', 'content': 'r' * 4000}] * 7
        c = mod.lean_request(loop, today='2026-10-22')['messages']
        self.assertEqual(c[1]['role'], 'assistant')                                 # the call its results belong to
        self.assertTrue(c[1].get('tool_calls'))
        self.assertLessEqual(len(c[-1]['content']), mod.LEAN_CLIP_TOOL + 10)

    def test_relayed_body_is_lean_and_prefix_is_cached(self):
        self.request(controller_body())
        sent = json.loads((self.slots / 'last-body.json').read_text())
        self.assertTrue(sent['messages'][0]['content'].startswith('You are OpenUnum, the owner'))
        self.assertEqual(sent['messages'][-1]['content'], 'hello there')
        self.assertTrue(self.wait(lambda: any(c.startswith('save ') for c in self.calls())), self.calls())
        shape = [json.loads(l) for l in (self.od.state / 'ondemand.jsonl').read_text().splitlines()]
        shape = [r for r in shape if r.get('event') == 'request_shape'][-1]
        self.assertTrue(shape['lean'])
        self.assertGreater(shape['orig_bytes'], 30000)

    def test_force_close_makes_one_request_per_connection(self):
        h = b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\nKeep-Alive: timeout=5\r\nContent-Length: 2\r\n\r\n{}'
        out = mod.force_close(h)
        self.assertEqual(out.count(b'Connection: close'), 1)
        self.assertNotIn(b'keep-alive', out.lower().replace(b'connection: close', b''))
        self.assertTrue(out.endswith(b'\r\n\r\n{}'))

    def test_small_side_requests_keep_their_instructions(self):
        side = {'messages': [{'role': 'system', 'content': 'Extract facts as JSON.'}, {'role': 'user', 'content': 'x'}],
                'max_tokens': 700, 'temperature': 0}
        self.assertFalse(mod.wants_lean(side))
        self.assertTrue(mod.wants_lean(controller_body()))
        self.request(side)
        sent = json.loads((self.slots / 'last-body.json').read_text())
        self.assertEqual(sent['messages'][0]['content'], 'Extract facts as JSON.')

    def test_openunum_prewarm_is_answered_without_loading(self):
        a, b = socket.socketpair()
        data = json.dumps({'prompt': 'x' * 9000, 'n_predict': 0}).encode()
        a.sendall(b'POST /completion HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n' % len(data) + data)
        self.od.handle(b)
        resp = a.recv(65536)
        a.close()
        self.assertIn(b'200 OK', resp)
        self.assertFalse(self.od.running())
        self.assertEqual(self.calls(), [])

    def test_lean_off_file_restores_passthrough(self):
        (self.od.state / 'lean-off').write_text('')
        self.request(controller_body())
        sent = json.loads((self.slots / 'last-body.json').read_text())
        self.assertTrue(sent['messages'][0]['content'].startswith('You are OpenUnum S'))


FAKE_HANG = r"""
import http.server, json, os, select, sys, time
port = int(sys.argv[sys.argv.index('--port') + 1])
d = sys.argv[sys.argv.index('--dir') + 1]
def note(x):
    open(os.path.join(d, 'calls.log'), 'a').write(x + '\n')
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.send_header('Content-Length', '15'); self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0)); self.rfile.read(n)
        mode = open(os.path.join(d, 'mode')).read().strip() if os.path.exists(os.path.join(d, 'mode')) else 'hang'
        note('post ' + mode)
        if mode == 'ok':
            body = b'{"choices":[{"message":{"content":"fine"}}]}'
            self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers()
            self.wfile.write(body); return
        # a hung prefill: burn CPU until the client goes away (llama.cpp cancels on disconnect);
        # 'stubborn' keeps burning even after that (a backend that does not cancel)
        t0 = time.time(); closed = None
        while time.time() - t0 < 30:
            x = 0
            for i in range(20000): x += i
            if closed is None:
                r, _, _ = select.select([self.connection], [], [], 0)
                if r and not self.connection.recv(1, 2):    # MSG_PEEK: b'' = client closed
                    closed = time.time() - t0
                    note('client_closed %.1f' % closed)
                    if mode != 'stubborn':
                        return
http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
"""


class LimitsTest(unittest.TestCase):
    """Issue #75: per-request wall clock, retry budget, restart-safe state, stuck backend."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / 'fake.py').write_text(FAKE_HANG)
        self.bport = free_port()
        self.argv = [sys.executable, str(self.d / 'fake.py'), '--port', str(self.bport), '--dir', str(self.d)]
        self.od = self.make()

    def make(self, **kw):
        return mod.OnDemand(idle_s=60, argv=self.argv, backend_port=self.bport, hold=self.d / 'hold',
                            state=self.d / 'state', start_timeout_s=10, mid_cap=None, preexec=None, lean=True,
                            first_s=kw.get('first_s', 1.0), max_s=kw.get('max_s', 3.0), retry_max=2,
                            retry_window_s=600)

    def tearDown(self):
        self.od.unload('test')
        self.tmp.cleanup()

    def calls(self):
        f = self.d / 'calls.log'
        return f.read_text().splitlines() if f.exists() else []

    def request(self, body, od=None, path='/v1/chat/completions'):
        od = od or self.od
        a, b = socket.socketpair()
        data = json.dumps(body).encode()
        a.sendall(b'POST %s HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n' % (path.encode(), len(data)) + data)
        t0 = time.monotonic()
        t = threading.Thread(target=od.handle, args=(b,))
        t.start()
        resp = b''
        a.settimeout(20)
        try:
            while True:
                x = a.recv(65536)
                if not x:
                    break
                resp += x
        except OSError:
            pass
        el = time.monotonic() - t0
        t.join(10)
        a.close()
        return resp, el

    def log(self):
        f = self.d / 'state' / 'ondemand.jsonl'
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def wait(self, pred, secs=10):
        for _ in range(int(secs / 0.1)):
            if pred():
                return True
            time.sleep(0.1)
        return False

    BODY = {'model': 'm', 'stream': True, 'messages': [{'role': 'user', 'content': 'hang please'}]}

    def test_stream_without_output_is_cut_and_backend_cancels(self):
        resp, el = self.request(self.BODY)
        self.assertIn(b'504 Gateway Timeout', resp)
        self.assertIn(b'no_first_output', resp)
        self.assertLess(el, 4)
        self.assertTrue(self.wait(lambda: any(c.startswith('client_closed') for c in self.calls())))
        ab = [r for r in self.log() if r['event'] == 'request_abort']
        self.assertEqual(ab[0]['reason'], 'no_first_output')
        self.assertEqual(json.loads((self.d / 'state' / 'active.json').read_text()), {})

    def test_non_stream_gets_the_max_wall_clock(self):
        resp, el = self.request(dict(self.BODY, stream=False))
        self.assertIn(b'max_wall', resp)
        self.assertTrue(2.5 < el < 6, el)

    def test_retry_budget_refuses_third_attempt_without_backend_and_survives_restart(self):
        self.request(self.BODY)
        self.request(self.BODY)
        n = len([c for c in self.calls() if c.startswith('post')])
        self.assertEqual(n, 2)
        resp, el = self.request(self.BODY)
        self.assertIn(b'503', resp)
        self.assertIn(b'retry_budget', resp)
        self.assertLess(el, 1)
        self.assertEqual(len([c for c in self.calls() if c.startswith('post')]), 2)
        od2 = self.make()                       # proxy restart: the budget is persisted
        resp, _ = self.request(self.BODY, od=od2)
        self.assertIn(b'retry_budget', resp)
        other = {'model': 'm', 'stream': True, 'messages': [{'role': 'user', 'content': 'something else'}]}
        (self.d / 'mode').write_text('ok')
        resp, _ = self.request(dict(other, stream=False), od=od2)
        self.assertIn(b'fine', resp)
        od2.unload('test')

    def test_success_clears_the_budget(self):
        k = mod.retry_key(b'x\r\n\r\n' + json.dumps(self.BODY).encode())
        self.request(self.BODY)
        self.assertEqual(self.od.budget_count(k), 1)
        (self.d / 'mode').write_text('ok')
        resp, _ = self.request(dict(self.BODY, stream=False))     # same messages: same key
        self.assertIn(b'fine', resp)
        self.assertEqual(self.od.budget_count(k), 0)
        self.assertEqual(json.loads((self.d / 'state' / 'budget.json').read_text()), {})

    def test_restart_kills_orphan_backend_and_counts_interrupted_requests(self):
        self.assertTrue(self.od.ensure_backend())
        pid = self.od.proc.pid
        st = self.d / 'state'
        (st / 'active.json').write_text(json.dumps({'1-1': {'t0': time.time() - 5, 'key': 'abc'}}))
        od2 = self.make()                       # new proxy: does not own the running backend
        out = od2.reap_previous()
        self.assertEqual(out, {'orphan': pid, 'interrupted': 1})
        self.assertTrue(self.wait(lambda: self.od.proc.poll() is not None, 5))
        self.assertEqual(od2.budget_count('abc'), 1)
        self.assertFalse((st / 'backend.json').exists())
        self.assertEqual(od2.reap_previous(), {'orphan': None, 'interrupted': 0})

    def test_reap_ignores_unrelated_pid(self):
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
        try:
            (self.d / 'state' / 'backend.json').write_text(json.dumps({'pid': p.pid}))
            self.assertEqual(self.od.reap_previous()['orphan'], None)
            self.assertIsNone(p.poll())
        finally:
            p.kill(); p.wait()

    def test_stubborn_backend_is_unloaded_after_abort(self):
        (self.d / 'mode').write_text('stubborn')
        resp, _ = self.request(self.BODY)
        self.assertIn(b'504', resp)
        pid = self.od.proc.pid
        self.assertTrue(self.wait(lambda: any(r['event'] == 'stuck_backend' for r in self.log()), 15))
        self.assertTrue(self.wait(lambda: self.od.proc is None or self.od.proc.poll() is not None, 5))
        self.assertTrue(any(r['event'] == 'unload' and r['reason'] == 'stuck_after_abort' and r['pid'] == pid
                            for r in self.log()))

    def test_abort_endpoint_stops_inflight(self):
        od = self.make(first_s=0, max_s=0)      # no limits: only the external abort can stop it
        out = {}
        th = threading.Thread(target=lambda: out.update(r=self.request(self.BODY, od=od)))
        th.start()
        self.assertTrue(self.wait(lambda: len(od.inflight) == 1, 10))
        a, b = socket.socketpair()
        a.sendall(b'POST /_s22/abort HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n')
        od.handle(b)
        self.assertIn(b'"aborted": 1', a.recv(4096))
        a.close()
        th.join(10)
        self.assertIn(b'external', out['r'][0])
        od.unload('test')


class FakeProc:
    def __init__(self, pid=4242):
        self.pid, self.rc = pid, None

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        self.rc = 0
        return 0


class ThermalGuardTest(unittest.TestCase):
    """The guard with a fake temp reader, clock, sleep and signal function: no real signals, no threads, no sleeps."""

    def make(self, env=None, temps=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [0.0]
        self.temp = [50.0]
        self.sigs = []

        def sleep(s):
            self.now[0] += s
            if temps:
                self.temp[0] = temps.pop(0) if temps else self.temp[0]
        self.od = mod.OnDemand(idle_s=600, argv=['x'], backend_port=1, hold=Path(self.tmp.name) / 'hold',
                               state=Path(self.tmp.name) / 'state', mid_cap=None, preexec=None,
                               clock=lambda: self.now[0], guard_env=env or {},
                               temp_fn=lambda: self.temp[0], guard_sleep=sleep,
                               sig_fn=lambda pg, sig: self.sigs.append((pg, int(sig))))
        self.od.proc = FakeProc()
        self.g = self.od.guard
        return self.g

    def events(self):
        p = Path(self.tmp.name) / 'state' / 'ondemand.jsonl'
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def names(self):
        return [e['event'] for e in self.events() if e['event'].isupper() or '-' in e['event']]

    def test_pace_waits_until_cool_then_forwards(self):
        g = self.make(temps=[63, 62.5, 61])
        self.temp[0] = 64
        waited = g.pace_wait()
        self.assertEqual(waited, 3.0)
        ev = [e for e in self.events() if e['event'] == 'PACE'][0]
        self.assertEqual((ev['temp'], ev['temp_end']), (64, 61))

    def test_pace_gives_up_after_max_and_below_limit_does_not_wait(self):
        g = self.make(env={'S22_LLAMA_PACE_MAX_S': '5'})
        self.temp[0] = 66
        self.assertEqual(g.pace_wait(), 5.0)
        self.temp[0] = 40
        self.assertEqual(g.pace_wait(), 0.0)
        self.assertEqual(self.names(), ['PACE'])

    def test_pause_then_resume_when_cooled(self):
        g = self.make()
        self.temp[0] = 69.5
        g.tick()
        self.assertEqual(self.sigs, [(4242, signal.SIGSTOP)])
        self.now[0] += 10
        self.temp[0] = 64                    # not below RESUME_C (63) yet: stays stopped
        g.tick()
        self.assertEqual(len(self.sigs), 1)
        self.now[0] += 5
        self.temp[0] = 62
        g.tick()
        self.assertEqual(self.sigs[-1], (4242, signal.SIGCONT))
        self.assertEqual(self.names(), ['PAUSE', 'RESUME'])
        self.assertEqual(self.events()[-1]['paused_s'], 15.0)
        self.assertFalse(g.paused)

    def test_pause_timeout_resumes_even_if_hot_once(self):
        g = self.make()
        self.temp[0] = 70
        g.tick()
        self.now[0] += 45
        self.temp[0] = 66                    # timeout, but below the pause limit: resumes, no strike
        g.tick()
        self.assertEqual([s for _, s in self.sigs], [signal.SIGSTOP, signal.SIGCONT])
        self.assertEqual(g.strikes, 0)

    def test_double_trip_stops_backend_and_answers_503_thermal(self):
        g = self.make()
        self.temp[0] = 71
        g.tick()                              # PAUSE
        self.now[0] += 45
        g.tick()                              # timeout, still hot: RESUME, strike 1
        self.assertEqual(g.strikes, 1)
        g.tick()                              # hot again: PAUSE
        self.now[0] += 45
        with mock.patch.object(self.od, 'unload') as unload:
            g.tick()                          # timeout, still hot: RESUME, strike 2 -> THERMAL-STOP
            for _ in range(50):
                if unload.called:
                    break
                time.sleep(0.02)
            unload.assert_called_once_with('thermal')
        self.assertEqual(self.names(), ['PAUSE', 'RESUME', 'PAUSE', 'RESUME', 'THERMAL-STOP'])
        self.assertTrue(g.refuse())           # new generation requests: 503 until below pace limit
        self.temp[0] = 70
        self.assertTrue(g.refuse())
        self.temp[0] = 55
        self.assertFalse(g.refuse())
        body = json.loads(mod.THERMAL_BODY)
        self.assertEqual(body['error']['type'], 'thermal')

    def test_thermal_abort_sends_503_thermal_to_a_waiting_client(self):
        self.make()
        a, b = socket.socketpair()
        up1, up2 = socket.socketpair()
        self.addCleanup(lambda: [s.close() for s in (a, b, up1, up2)])
        with mock.patch.object(self.od, 'save_inflight'), mock.patch.object(socket, 'create_connection',
                                                                            return_value=up1):
            t = threading.Thread(target=self.od.relay, args=(a, b'POST /v1/chat/completions HTTP/1.1\r\n\r\n'),
                                 kwargs={'limits': (0, 0), 'info': {}}, daemon=True)
            t.start()
            for _ in range(100):
                if self.od.inflight:
                    break
                time.sleep(0.02)
            self.assertEqual(self.od.abort_all('thermal'), 1)
            t.join(5)
        b.settimeout(2)
        self.assertIn(b'503', b.recv(4096))

    def test_sigcont_goes_before_any_stop(self):
        g = self.make()
        self.temp[0] = 72
        g.tick()                              # paused
        self.assertEqual(self.sigs[-1][1], signal.SIGSTOP)
        self.od.proc = mock.Mock(pid=4242, **{'poll.return_value': None, 'wait.return_value': 0})
        self.od.unload('idle')                # idle / shutdown path
        self.assertEqual([s for _, s in self.sigs], [signal.SIGSTOP, signal.SIGCONT, signal.SIGTERM])
        self.assertFalse(g.paused)

    def test_sigcont_before_unload_in_thermal_stop(self):
        g = self.make()
        self.temp[0] = 72
        g.tick()
        g.paused_pid = 4242
        g.strikes = 1
        self.now[0] += 45
        with mock.patch.object(self.od, 'unload') as unload:
            g.tick()
            for _ in range(50):
                if unload.called:
                    break
                time.sleep(0.02)
        conts = [s for _, s in self.sigs].count(signal.SIGCONT)
        self.assertGreaterEqual(conts, 1)
        self.assertEqual([s for _, s in self.sigs][0], signal.SIGSTOP)

    def test_guard_disabled_never_signals_or_waits(self):
        g = self.make(env={'S22_LLAMA_GUARD': '0'})
        self.temp[0] = 95
        g.tick()
        self.assertEqual(g.pace_wait(), 0.0)
        self.assertFalse(g.refuse())
        self.assertEqual(self.sigs, [])
        self.assertEqual(self.events(), [])

    def test_unreadable_zones_leave_guard_inert(self):
        self.assertIsNone(mod.read_temp_c(('/nonexistent/zone0', '/nonexistent/zone1')))
        g = self.make()
        self.temp[0] = None
        g.tick()
        self.assertEqual(g.pace_wait(), 0.0)
        self.assertEqual(self.sigs, [])

    def test_env_defaults(self):
        g = self.make()
        self.assertEqual((g.pace_c, g.pace_max_s, g.pause_c, g.resume_c, g.pause_max_s), (62, 20, 69, 63, 45))
        g = self.make(env={'S22_LLAMA_PAUSE_C': '58', 'S22_LLAMA_RESUME_C': '54'})
        self.assertEqual((g.pause_c, g.resume_c), (58, 54))

    def test_fix1_sensors_lost_while_paused_resumes_at_once(self):
        g = self.make()
        self.temp[0] = 72
        g.tick()
        self.assertTrue(g.paused)
        self.temp[0] = None
        g.tick()
        self.assertEqual(self.sigs[-1], (4242, signal.SIGCONT))
        self.assertFalse(g.paused)
        self.assertEqual(self.events()[-1]['reason'], 'no_sensor')

    def test_fix2_hold_clears_without_sensor_and_expires(self):
        g = self.make()
        g.hot_hold, g.hot_hold_at = True, self.now[0]
        self.temp[0] = 70
        self.assertTrue(g.refuse())
        self.now[0] += 121
        self.assertFalse(g.refuse())                  # expired while still hot
        g.hot_hold, g.hot_hold_at = True, self.now[0]
        self.temp[0] = None
        self.assertFalse(g.refuse())                  # sensors lost

    def test_fix3_no_model_load_while_hold_in_force(self):
        g = self.make()
        self.od.proc = None
        g.hot_hold, g.hot_hold_at = True, self.now[0]
        self.temp[0] = 70
        with mock.patch.object(subprocess, 'Popen') as popen:
            self.assertFalse(self.od.ensure_backend())
        popen.assert_not_called()

    def test_fix4_health_while_paused_comes_from_cache(self):
        g = self.make()
        g.paused_pid = 4242
        self.od.cache['/health'] = b'{"status":"cached"}'
        a, b = socket.socketpair()
        self.addCleanup(lambda: (a.close(), b.close()))
        a.sendall(b'GET /health HTTP/1.1\r\n\r\n')
        with mock.patch.object(self.od, 'backend_healthy', side_effect=AssertionError('backend touched')):
            self.od.handle(b)
        a.settimeout(2)
        self.assertIn(b'cached', a.recv(4096))

    def test_fix4_probe_relay_read_timeout_sends_nothing(self):
        self.make()
        a, b = socket.socketpair()
        up1, up2 = socket.socketpair()
        self.addCleanup(lambda: [x.close() for x in (a, b, up1, up2)])
        info = {}
        t0 = time.time()
        with mock.patch.object(socket, 'create_connection', return_value=up1):
            self.od.relay(a, b'GET /health HTTP/1.1\r\n\r\n', count=False, info=info, read_timeout=0.3)
        self.assertLess(time.time() - t0, 5)
        self.assertFalse(info.get('sent'))

    def test_fix5_paused_time_is_not_counted_against_deadlines(self):
        g = self.make()
        self.temp[0] = 72
        g.tick()
        self.assertEqual(g.epoch, 1)
        self.now[0] += 30
        self.assertEqual(g.paused_seconds(), 30)      # still paused
        self.temp[0] = 50
        g.tick()
        self.now[0] += 5
        self.assertEqual(g.paused_seconds(), 30)      # resumed: total stays
        # the relay watchdog subtracts it: max_s 1 s must not fire while "100 s" were paused
        self.od.clock = time.monotonic
        a, b = socket.socketpair()
        up1, up2 = socket.socketpair()
        self.addCleanup(lambda: [x.close() for x in (a, b, up1, up2)])
        calls = []
        g.paused_seconds = lambda: 0.0 if not calls and not calls.append(1) else 100.0
        with mock.patch.object(self.od, 'save_inflight'), mock.patch.object(socket, 'create_connection', return_value=up1):
            th = threading.Thread(target=self.od.relay, args=(a, b'POST /v1/chat/completions HTTP/1.1\r\n\r\n'),
                                  kwargs={'limits': (0, 1.0), 'info': {}}, daemon=True)
            th.start()
            time.sleep(2.2)
            self.assertEqual(len(self.od.inflight), 1)    # not aborted by max_wall
            self.od.abort_all('test')
            th.join(5)

    def test_fix6_ensure_backend_waits_for_resume_without_touching_backend(self):
        g = self.make()
        g.paused_pid = 4242
        threading.Timer(0.5, lambda: setattr(g, 'paused_pid', None)).start()
        with mock.patch.object(self.od, 'backend_healthy', side_effect=AssertionError), \
                mock.patch.object(self.od, 'refresh_cache', side_effect=AssertionError), \
                mock.patch.object(self.od, 'restore_slot', side_effect=AssertionError):
            self.assertTrue(self.od.ensure_backend('k'))

    def test_fix7_stale_pause_gets_sigcont(self):
        g = self.make()
        g.paused_pid, g.paused_at = 999, self.now[0]
        self.temp[0] = 50
        g.tick()
        self.assertIn((999, signal.SIGCONT), self.sigs)
        self.assertFalse(g.paused)

    def test_fix8_abort_all_runs_outside_the_guard_lock(self):
        g = self.make()
        seen = []
        self.od.abort_all = lambda reason: seen.append(g.lock.locked()) or 0
        with mock.patch.object(self.od, 'unload'):
            g.thermal_stop(70)
            g.paused_pid, g.paused_at, g.strikes = 4242, 0.0, 1
            self.temp[0] = 71
            self.now[0] += 50
            g.tick()
        self.assertEqual(seen, [False, False])

    def test_unload_clears_pause_under_the_lock(self):
        g = self.make()
        g.paused_pid = 4242
        self.od.proc = mock.Mock(pid=4242, **{'poll.return_value': None, 'wait.return_value': 0})
        self.od.unload('x')
        self.assertFalse(g.paused)

    def test_emergency_stop_with_lock_held_and_backend_paused(self):
        """The SIGTERM handler used to call unload(), which needs self.lock; a request thread held it."""
        g = self.make()
        g.paused_pid = 4242
        self.od.proc = mock.Mock(pid=4242, **{'poll.return_value': None, 'wait.return_value': 0})
        self.od.lock.acquire()                 # as ensure_backend does while it waits on the paused backend
        try:
            done = threading.Event()
            threading.Thread(target=lambda: (self.od.emergency_stop(), done.set()), daemon=True).start()
            self.assertTrue(done.wait(5), 'emergency_stop blocked on self.lock')
        finally:
            self.od.lock.release()
        sigs = [s for _, s in self.sigs]
        self.assertEqual(sigs[0], signal.SIGCONT)
        self.assertIn(signal.SIGTERM, sigs)
        self.assertTrue(self.od.shutting_down)
        self.temp[0] = 90
        g.tick()                               # no re-pause once shutting down
        self.assertNotIn(signal.SIGSTOP, sigs[3:])

    def test_sigterm_while_backend_paused_exits_fast_and_leaves_no_child(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        tf = d / 'temp'
        tf.write_text('80000\n')
        port, bport = free_port(), free_port()
        env = dict(os.environ, S22_LLAMA_GUARD='1', S22_LLAMA_TEMP_PATHS=str(tf), S22_LLAMA_PACE_MAX_S='1')
        w = subprocess.Popen([sys.executable, str(HERE / 's22-llama-ondemand.py'), 'serve', '--port', str(port),
                              '--backend-port', str(bport), '--state', str(d / 'st'),
                              '--backend-argv', json.dumps(['sleep', '600'])], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: w.poll() is None and w.kill())
        for _ in range(100):
            try:
                socket.create_connection(('127.0.0.1', port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        # a request: loads `sleep` (never healthy), holding the proxy's lock in ensure_backend
        threading.Thread(target=lambda: _try_post(port), daemon=True).start()
        log = d / 'st' / 'ondemand.jsonl'
        bpid = None
        for _ in range(150):
            time.sleep(0.2)
            txt = log.read_text() if log.exists() else ''
            if '"PAUSE"' in txt:
                bpid = [json.loads(ln)['pid'] for ln in txt.splitlines() if '"PAUSE"' in ln][0]
                break
        self.assertIsNotNone(bpid, 'guard never paused the fake backend')
        self.assertIn('State:\tT', Path(f'/proc/{bpid}/status').read_text())
        t0 = time.time()
        w.send_signal(signal.SIGTERM)
        w.wait(15)
        self.assertLess(time.time() - t0, 15)
        time.sleep(0.3)
        alive = Path(f'/proc/{bpid}/status').exists() and 'Z' not in Path(f'/proc/{bpid}/status').read_text().split('State:')[1][:4]
        self.assertFalse(alive, 'backend left behind')


def _try_post(port):
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/chat/completions', data=b'{"messages":[]}',
                                     headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(req, timeout=60).read()
    except Exception:  # noqa: BLE001
        pass


def decode_chunked(raw: bytes) -> bytes:
    out, i = b'', 0
    while True:
        j = raw.index(b'\r\n', i)
        n = int(raw[i:j], 16)
        if n == 0:
            assert raw[j:] == b'\r\n\r\n', raw[j:]
            return out
        out += raw[j + 2:j + 2 + n]
        assert raw[j + 2 + n:j + 4 + n] == b'\r\n'
        i = j + 4 + n


def sse(text, id_='cmpl-1'):
    j = {'id': id_, 'model': 'm', 'created': 5, 'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': None}]}
    return ('data: ' + json.dumps(j, ensure_ascii=False) + '\n\n').encode()


SSE_HEAD = b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n'


def chunk(b):
    return b'%x\r\n' % len(b) + b + b'\r\n'


class CutNoticeTest(unittest.TestCase):
    def reframe(self, *pieces):
        rf = mod.SSEReframer()
        return rf, b''.join(rf.feed(p) for p in pieces)

    def events(self, raw):
        head, _, body = raw.partition(b'\r\n\r\n')
        return [e for e in decode_chunked(body).decode().split('\n\n') if e]

    def test_language_from_streamed_text_then_from_last_user_message(self):
        rf, _ = self.reframe(SSE_HEAD + chunk(sse('\u0393\u03b5\u03b9\u03b1')))
        end, lang = rf.cut_ending(b'{}')
        self.assertEqual(lang, 'gr')
        self.assertIn('\u03a0\u03c1\u03ad\u03c0\u03b5\u03b9', end.decode())
        rf, _ = self.reframe(SSE_HEAD + chunk(sse('Hello')))
        self.assertEqual(rf.cut_ending(json.dumps({'messages': [{'role': 'user', 'content': '\u03b3\u03b5\u03b9\u03b1'}]}).encode())[1], 'en')
        rf, _ = self.reframe(SSE_HEAD + chunk(b'data: {"id":"x","choices":[{"delta":{"role":"assistant"}}]}\n\n'))
        body = json.dumps({'messages': [{'role': 'user', 'content': 'x'}, {'role': 'user', 'content': '\u03b3\u03b5\u03b9\u03b1 \u03c3\u03bf\u03c5'}]}).encode()
        self.assertEqual(rf.cut_ending(body)[1], 'gr')         # nothing streamed yet: the last user message decides

    def test_partial_event_is_dropped_and_framing_stays_valid(self):
        full = sse('Hello') + sse(' wor')
        rf, out = self.reframe(SSE_HEAD + chunk(full[:-7]))      # backend chunk ends mid-event, mid-JSON
        end, _ = rf.cut_ending(b'{}')
        evs = self.events(out + end)
        self.assertEqual(len(evs), 1 + 3)                         # Hello, notice, finish, DONE ((' wor' dropped)
        self.assertNotIn('wor', ''.join(evs))
        self.assertEqual(json.loads(evs[1][5:])['choices'][0]['delta']['content'], mod.CUT_NOTICE_EN)
        fin = json.loads(evs[2][5:])
        self.assertEqual(fin['choices'][0]['finish_reason'], 'length')
        self.assertEqual((fin['id'], fin['model'], fin['created']), ('cmpl-1', 'm', 5))
        self.assertEqual(evs[3], 'data: [DONE]')

    def test_backend_chunks_split_anywhere_still_reframe_cleanly(self):
        raw = SSE_HEAD + chunk(sse('a')) + chunk(sse('b') + sse('c')) + b'0\r\n\r\n'
        rf, out = self.reframe(*[raw[i:i + 3] for i in range(0, len(raw), 3)])
        self.assertEqual([json.loads(e[5:])['choices'][0]['delta']['content'] for e in self.events(out)], ['a', 'b', 'c'])
        self.assertTrue(rf.done)
        self.assertIsNone(rf.cut_ending(b'{}'))                   # finished normally: nothing to add

    def test_disabled_by_empty_env_and_non_sse_passthrough(self):
        rf, _ = self.reframe(SSE_HEAD + chunk(sse('Hello')))
        with mock.patch.dict(os.environ, {'S22_LLAMA_CUT_NOTICE_EN': '', 'S22_LLAMA_CUT_NOTICE_GR': ''}):
            self.assertIsNone(rf.cut_ending(b'{}'))
        with mock.patch.dict(os.environ, {'S22_LLAMA_CUT_NOTICE_EN': 'Stop.'}):
            rf, out = self.reframe(SSE_HEAD + chunk(sse('Hi')))
            self.assertIn(b'Stop.', rf.cut_ending(b'{}')[0])
        rf = mod.SSEReframer()
        err = b'HTTP/1.1 500 Err\r\nContent-Length: 2\r\n\r\n{}'
        self.assertEqual(rf.feed(err), err)
        self.assertIsNone(rf.cut_ending(b'{}'))

    def test_no_bytes_sent_gives_503_thermal(self):
        tg = ThermalGuardTest('test_env_defaults')
        tg.make()
        od = tg.od
        a, b = socket.socketpair()
        up1, up2 = socket.socketpair()
        self.addCleanup(lambda: [x.close() for x in (a, b, up1, up2)])
        req = b'POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 17\r\n\r\n{"stream": true}'
        with mock.patch.object(od, 'save_inflight'), mock.patch.object(socket, 'create_connection', return_value=up1):
            th = threading.Thread(target=od.relay, args=(a, req), kwargs={'limits': (0, 0), 'info': {}}, daemon=True)
            th.start()
            for _ in range(100):
                if od.inflight:
                    break
                time.sleep(0.02)
            up2.sendall(SSE_HEAD)                                 # headers only: no event yet, so nothing is forwarded
            time.sleep(0.2)
            od.abort_all('thermal')
            th.join(5)
        b.settimeout(2)
        got = b.recv(4096)
        self.assertTrue(got.startswith(b'HTTP/1.1 503'), got)
        self.assertIn(b'"thermal"', got)

    def test_guard_cut_of_a_live_stream_ends_with_notice_and_done(self):
        """Subprocess: slow SSE backend, hot sensor appears mid-stream, guard pauses twice then thermal-stops."""
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        (d / 'fake.py').write_text(FAKE_SSE)
        tf = d / 'temp'
        tf.write_text('40000\n')
        port, bport = free_port(), free_port()
        env = dict(os.environ, S22_LLAMA_GUARD='1', S22_LLAMA_TEMP_PATHS=str(tf), S22_LLAMA_PAUSE_MAX_S='1')
        w = subprocess.Popen([sys.executable, str(HERE / 's22-llama-ondemand.py'), 'serve', '--port', str(port),
                              '--backend-port', str(bport), '--state', str(d / 'st'),
                              '--backend-argv', json.dumps([sys.executable, str(d / 'fake.py'), '--port', str(bport)])],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (w.poll() is None and w.kill(), w.wait()))
        for _ in range(100):
            try:
                socket.create_connection(('127.0.0.1', port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        c = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
        c.request('POST', '/v1/chat/completions', json.dumps({'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]}),
                  {'Content-Type': 'application/json'})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        got = b''
        while got.count(b'tok') < 3:                  # a few events are through: now it gets hot
            got += r.read1(4096) if hasattr(r, 'read1') else r.read(1)
        tf.write_text('80000\n')
        rest = r.read()                              # http.client validates the chunked framing; IncompleteRead if broken
        events = [e for e in (got + rest).decode().split('\n\n') if e]
        self.assertEqual(events[-1], 'data: [DONE]')
        fin = json.loads(events[-2][5:])
        self.assertEqual(fin['choices'][0]['finish_reason'], 'length')
        note = json.loads(events[-3][5:])['choices'][0]['delta']['content']
        self.assertEqual(note, mod.CUT_NOTICE_EN)
        self.assertGreaterEqual(sum('tok' in e for e in events[:-3]), 3)
        self.assertEqual(fin['id'], 'fake-1')
        self.assertEqual(r.read(), b'')               # clean EOF
        for _ in range(50):                          # THERMAL-STOP is logged just after the cut
            txt = (d / 'st' / 'ondemand.jsonl').read_text()
            if '"THERMAL-STOP"' in txt:
                break
            time.sleep(0.1)
        self.assertIn('"CUT-NOTICE"', txt)
        self.assertIn('"THERMAL-STOP"', txt)


FAKE_SSE = r'''
import http.server, json, sys, time
port = int(sys.argv[sys.argv.index('--port') + 1])
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *a): pass
    def do_GET(self):
        b = b'{"status":"ok"}'
        self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.send_response(200); self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Transfer-Encoding', 'chunked'); self.end_headers()
        try:
            for i in range(200):
                ev = ('data: ' + json.dumps({'id': 'fake-1', 'model': 'fake', 'created': 1, 'choices': [{'index': 0, 'delta': {'content': 'tok%d ' % i}, 'finish_reason': None}]}) + '\n\n').encode()
                self.wfile.write(b'%x\r\n' % len(ev) + ev + b'\r\n'); self.wfile.flush(); time.sleep(0.25)
        except OSError:
            pass
http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
'''


if __name__ == '__main__':
    unittest.main()
