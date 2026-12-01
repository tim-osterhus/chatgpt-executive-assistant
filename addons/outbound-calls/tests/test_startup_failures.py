"""Startup deadline, error preservation, bounded stderr, and quick-tunnel readiness. Offline only.

In-process fakes for the app-server pipes and for HTTP, plus a fake clock for the readiness loop.
No provider, Twilio, cloudflared, network or phone call is involved.
"""
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import call_runner  # noqa: E402
import phone_bridge  # noqa: E402
import phone_call  # noqa: E402
from phone_call import TunnelSetupError, wait_for_tunnel_health  # noqa: E402
import app_server  # noqa: E402
from app_server import AppServer, AppServerError, redact_log_text  # noqa: E402
import sdk_phone  # noqa: E402
import voice_session  # noqa: E402

NONCE = 'n' * 43
HOST = 'quiet-example-host.trycloudflare.com'
URL = 'https://' + HOST
TARGET = '+15553334444'


class FakeProcess:
    """Stands in for the app-server: scripted replies, real StreamReaders for the pipes."""

    def __init__(self, handler=None, stderr=b'', exits_on_stdin_close=True):
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdin = SimpleNamespace(write=self._write, drain=AsyncMock(), close=self._stdin_closed)
        self.returncode = None
        self.handler = handler or (lambda message: None)
        self.exits_on_stdin_close = exits_on_stdin_close
        self.exited = asyncio.Event()
        self.killed = False
        self.sent = []
        if stderr:
            self.stderr.feed_data(stderr)

    def _write(self, data):
        for line in data.splitlines():
            message = json.loads(line)
            self.sent.append(message)
            self.handler(message)

    def _stdin_closed(self):
        if self.exits_on_stdin_close:
            self.exit(0)

    def reply(self, id_, result, delay=0.0):
        asyncio.get_running_loop().call_later(delay, self.emit, {'id': id_, 'result': result})

    def emit(self, message):
        if self.returncode is None:
            self.stdout.feed_data(json.dumps(message).encode() + b'\n')

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof(); self.stderr.feed_eof(); self.exited.set()

    async def wait(self):
        await self.exited.wait()
        return self.returncode

    def terminate(self):
        self.exit(-15)

    def kill(self):
        self.killed = True
        self.exit(-9)


def standard_server(app, delays=None):
    """Replies like a healthy app-server; `delays` maps method to seconds before the reply."""
    delays = delays or {}
    profile = app.backend_profile
    results = {
        'initialize': {}, 'account/read': {'account': {'type': 'chatgpt'}},
        'thread/realtime/listVoices': {'voices': {'v1': [], 'v2': ['sol']}},
        'thread/start': {'model': profile['model'], 'reasoningEffort': profile['effort'], 'thread': {'id': 'thread-1'},
                         'serviceTier': 'fast' if profile['service_tier'] == 'fast' else 'default'},
    }
    holder = {}
    def handle(message):
        if message.get('id') is not None and message['method'] in results:
            holder['process'].reply(message['id'], results[message['method']], delays.get(message['method'], 0))
    return handle, holder


def spawn(process):
    return patch.object(app_server.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))


def secret_samples():
    """Built at runtime so this file itself carries no token-shaped text."""
    jwt = '.'.join(['ey' + 'J' + 'hbGciOiJSUzI1NiJ9', 'ey' + 'J' + 'zdWIiOiJ1c2VyIn0', 'c2lnbmF0dXJlLWJ5dGVz'])
    key = 'sk' + '-' + 'A1b2C3d4' * 5
    return jwt, key


class InitializeDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def open_app(self, delays, **limits):
        app = AppServer({})
        handler, holder = standard_server(app, delays)
        process = holder['process'] = FakeProcess(handler)
        with spawn(process), patch.multiple(app_server, **limits):
            await app.open(Path('.'))
        return app, process

    def test_budgets_cover_observed_cold_start_and_leave_ordinary_requests_alone(self):
        self.assertGreater(app_server.INITIALIZE_TIMEOUT_SECONDS, 9)  # observed startup was about 9 seconds
        self.assertEqual(app_server.RPC_TIMEOUT_SECONDS, 7)
        self.assertEqual(app_server.REALTIME_START_TIMEOUT_SECONDS, 22)

    async def test_slow_initialize_passes_only_with_its_own_startup_budget(self):
        delays = {'initialize': 0.15}
        app, process = await self.open_app(delays, RPC_TIMEOUT_SECONDS=0.05, INITIALIZE_TIMEOUT_SECONDS=0.6)
        self.assertEqual(app.stage, 'app_server_ready')
        self.assertGreaterEqual(app.result['rpc_elapsed_seconds']['initialize'], 0.1)
        self.assertNotIn('app_server_failure', app.result)
        await app.close()
        # The former single limit (here 0.05s for everything) misses the same reply.
        old = AppServer({}); handler, holder = standard_server(old, delays); holder['process'] = FakeProcess(handler)
        with spawn(holder['process']), patch.multiple(app_server, RPC_TIMEOUT_SECONDS=0.05, INITIALIZE_TIMEOUT_SECONDS=0.05):
            with self.assertRaisesRegex(AppServerError, 'app_server_initialize_timeout'):
                await old.open(Path('.'))
        await old.close()

    async def test_ordinary_request_keeps_the_general_limit(self):
        app, process = await self.open_app({}, RPC_TIMEOUT_SECONDS=0.05, INITIALIZE_TIMEOUT_SECONDS=0.6)
        handler, holder = standard_server(app, {'account/read': 0.2}); holder['process'] = process; process.handler = handler
        with patch.multiple(app_server, RPC_TIMEOUT_SECONDS=0.05, INITIALIZE_TIMEOUT_SECONDS=0.6):
            with self.assertRaisesRegex(AppServerError, 'app_server_rpc_timeout'):
                await app.request('account/read', {'refreshToken': False})
        self.assertEqual(app.result['app_server_failure']['rpc'], 'account/read')
        await app.close()

    async def test_initialize_timeout_keeps_cause_stage_and_timing_without_payloads(self):
        app = AppServer({})
        process = FakeProcess()  # never answers
        with spawn(process), patch.multiple(app_server, INITIALIZE_TIMEOUT_SECONDS=0.05):
            with self.assertRaises(AppServerError) as caught:
                await app.open(Path('.'))
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)
        failure = app.result['app_server_failure']
        self.assertEqual({k: failure[k] for k in ('stage', 'error_type', 'rpc', 'timeout_seconds')},
                         {'stage': 'initialize', 'error_type': 'TimeoutError', 'rpc': 'initialize', 'timeout_seconds': 0.05})
        self.assertGreaterEqual(failure['elapsed_seconds'], 0.04)
        self.assertNotIn('clientInfo', json.dumps(app.result))
        self.assertEqual(app.pending, {})
        # Cleanup closes stdin; the resulting EOF is ours and must not replace the original cause.
        await app.close()
        self.assertNotIn('provider_error_category', app.result)
        self.assertEqual(app.result['app_server_failure'], failure)
        self.assertEqual(app.result['app_server_exit_code'], 0)
        self.assertTrue(app.reader.done() and app.stderr_task.done())

    async def test_unexpected_eof_during_startup_is_a_genuine_failure_with_cleanup(self):
        app = AppServer({})
        process = FakeProcess(stderr=b'fatal: cannot start\n')
        asyncio.get_running_loop().call_later(0.02, process.exit, 3)
        with spawn(process):
            with self.assertRaisesRegex(AppServerError, 'app_server_stream_closed'):
                await app.open(Path('.'))
        self.assertTrue(app.failed.is_set())
        self.assertEqual(app.result['provider_error_category'], 'app_server_stream_closed')
        self.assertEqual(app.result['app_server_failure']['error_type'], 'stream_closed')
        self.assertEqual(app.result['app_server_failure']['stage'], 'initialize')
        await app.close()
        self.assertEqual(app.result['app_server_exit_code'], 3)
        self.assertIn('fatal: cannot start', app.result['app_server_stderr']['tail'])

    async def test_blocked_send_counts_against_the_same_initialize_deadline(self):
        app = AppServer({})
        process = FakeProcess()
        async def stuck():  # the peer stopped reading its pipe
            await asyncio.sleep(3600)
        process.stdin.drain = stuck
        with spawn(process), patch.multiple(app_server, INITIALIZE_TIMEOUT_SECONDS=0.05):
            with self.assertRaisesRegex(AppServerError, 'app_server_initialize_timeout'):
                async with asyncio.timeout(5):  # a regression would hang here, not time out
                    await app.open(Path('.'))
        self.assertEqual(app.result['app_server_failure']['rpc'], 'initialize')
        self.assertLess(app.result['app_server_failure']['elapsed_seconds'], 1)
        self.assertEqual(app.pending, {})
        await app.close()

    async def test_close_is_bounded_and_kills_when_cancelled_or_unresponsive(self):
        app = AppServer({})
        process = FakeProcess(exits_on_stdin_close=False)
        with spawn(process), patch.multiple(app_server, INITIALIZE_TIMEOUT_SECONDS=0.05):
            with self.assertRaises(AppServerError):
                await app.open(Path('.'))
        closing = asyncio.create_task(app.close())
        await asyncio.sleep(0.05)  # waiting for a process that ignored stdin EOF
        self.assertFalse(closing.done())
        closing.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        self.assertTrue(process.killed)
        self.assertTrue(app.reader.done() and app.stderr_task.done())
        self.assertEqual(app.result['app_server_exit_code'], -9)

    async def test_cancelled_open_leaves_nothing_behind_after_close(self):
        app = AppServer({})
        process = FakeProcess()
        with spawn(process):
            opening = asyncio.create_task(app.open(Path('.')))
            await asyncio.sleep(0.02)
            opening.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await opening
        self.assertEqual(app.pending, {})
        await app.close()
        self.assertIsNotNone(process.returncode)
        self.assertTrue(app.reader.done() and app.stderr_task.done())

    async def test_normal_close_after_realtime_is_not_reported_as_a_failure(self):
        app, process = await self.open_app({}, RPC_TIMEOUT_SECONDS=1, INITIALIZE_TIMEOUT_SECONDS=1)
        await app.close()
        self.assertNotIn('app_server_failure', app.result)
        self.assertNotIn('provider_error_category', app.result)
        self.assertEqual(app.result['app_server_exit_code'], 0)

    async def test_close_stays_bounded_when_a_descendant_keeps_the_inherited_pipes_open(self):
        # A real owned child that ignores SIGTERM and forks a descendant holding its stdout/stderr. After SIGKILL the
        # child is reaped, yet asyncio's Process.wait() stays pending until every pipe closes.
        code = ('import os,signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); pid = os.fork()\n'
                'if pid == 0: time.sleep(60); os._exit(0)\n'
                'print("ready", pid, flush=True); time.sleep(60)')
        app = AppServer({'app_server_failure': {'stage': 'initialize', 'error_type': 'TimeoutError'}})
        # Its own session only so this test can remove the descendant afterwards; production spawning is unchanged.
        app.process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', code, stdin=asyncio.subprocess.PIPE,
                                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                           start_new_session=True)
        group = app.process.pid
        try:
            descendant = int((await asyncio.wait_for(app.process.stdout.readline(), 10)).split()[1])
            app.reader = asyncio.create_task(app.read())
            app.stderr_task = asyncio.create_task(app.drain_stderr())
            exited = AppServer.exited
            with patch.object(AppServer, 'exited', lambda self, seconds: exited(self, seconds / 20)):
                began = asyncio.get_running_loop().time()
                await asyncio.wait_for(app.close(), 6)  # unbounded before: hung after the kill
            self.assertLess(asyncio.get_running_loop().time() - began, 4)
            self.assertEqual(app.result['app_server_exit_code'], -9)
            self.assertTrue(app.reader.done() and app.stderr_task.done())
            self.assertEqual(app.result['cleanup_errors'], [{'stage': 'app_server', 'type': 'app_server_streams_held_open'}])
            self.assertEqual(app.result['app_server_failure'], {'stage': 'initialize', 'error_type': 'TimeoutError'})
            await asyncio.wait_for(app.process.wait(), 2)  # our pipe ends were released, so asyncio finishes too
            os.kill(descendant, 0)  # the descendant is outside this child's control; only the test removes it
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        for _ in range(100):
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.02)
        else:
            self.fail('test process group survived')

    async def test_tunnel_start_failure_cleanup_is_bounded_when_wait_never_finishes(self):
        process = SimpleNamespace(returncode=None, stderr=asyncio.StreamReader(), terminate=Mock(), kill=Mock())
        process.wait = lambda: asyncio.sleep(3600)  # stands in for a pipe still held after the kill
        real_wait_for = asyncio.wait_for
        async def scaled(aw, timeout):
            return await real_wait_for(aw, 0.05 if timeout == 3 else timeout)
        with patch.object(phone_call.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)), \
                patch.object(phone_call.shutil, 'which', Mock(return_value='/bin/false')), \
                patch.object(phone_call.asyncio, 'wait_for', scaled):
            diagnostics = {}
            with self.assertRaises(TunnelSetupError):
                await real_wait_for(phone_call.start_tunnel(1, diagnostics, registration_timeout=0.05), 2)
            with self.assertRaises(RuntimeError):
                def refuse(child):
                    raise RuntimeError('owner refused')
                await real_wait_for(phone_call.start_tunnel(1, {}, on_started=refuse), 2)
        self.assertEqual(diagnostics['failure_reason'], 'tunnel_registration_timeout')
        self.assertEqual(process.kill.call_count, 2)


    async def test_registration_timeout_survives_signal_races_and_joins_log_reader(self):
        reading = asyncio.Event()
        reader_task = None

        async def read_line():
            nonlocal reader_task
            reader_task = asyncio.current_task()
            await reading.wait()

        process = SimpleNamespace(returncode=None, stderr=SimpleNamespace(readline=read_line),
                                  terminate=Mock(side_effect=ProcessLookupError),
                                  kill=Mock(side_effect=ProcessLookupError),
                                  wait=AsyncMock(side_effect=[TimeoutError, 0]))
        diagnostics = {}
        try:
            with spawn(process), self.assertRaisesRegex(TunnelSetupError, 'tunnel_registration_timeout'):
                await phone_call.start_tunnel(1, diagnostics, registration_timeout=0.02)
            self.assertIsNotNone(reader_task)
            self.assertTrue(reader_task.cancelled())
            self.assertEqual(diagnostics['failure_reason'], 'tunnel_registration_timeout')
            self.assertNotIn('tunnel_cleanup_error_type', diagnostics)
            process.terminate.assert_called_once_with()
            process.kill.assert_called_once_with()
            self.assertEqual(process.wait.await_count, 2)
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)

    async def test_ownership_callback_failure_survives_unconfirmed_tunnel_shutdown(self):
        failure = TimeoutError('owner callback timed out')
        process = SimpleNamespace(returncode=None, stderr=SimpleNamespace(readline=AsyncMock()),
                                  terminate=Mock(side_effect=ProcessLookupError), kill=Mock(),
                                  wait=AsyncMock(side_effect=TimeoutError))
        diagnostics = {}

        def refuse(child):
            self.assertIs(child, process)
            raise failure

        with spawn(process), self.assertRaises(TimeoutError) as raised:
            await phone_call.start_tunnel(1, diagnostics, on_started=refuse)
        self.assertIs(raised.exception, failure)
        self.assertEqual(diagnostics['failure_reason'], 'tunnel_start_failed')
        self.assertEqual(diagnostics['tunnel_cleanup_error_type'], 'TimeoutError')
        self.assertEqual(process.wait.await_count, 2)
        process.stderr.readline.assert_not_awaited()


class StderrCaptureTests(unittest.IsolatedAsyncioTestCase):
    def test_redaction_removes_credentials_and_personal_identifiers_but_keeps_context(self):
        jwt, key = secret_samples()
        home = '/' + 'Users'  # assembled so this file carries no personal-looking path
        cases = [
            'Authorization: Bearer abc.def-ghi_jkl', 'authorization=Basic dXNlcjpwYXNz', 'Set-Cookie: session=abcdef; Path=/',
            'Cookie: a=1; b=2', 'retry with token ' + jwt + ' now', 'api ' + key + ' rejected',
            '{"access_token":"opaque-value-123","refresh_token": "second-value-456"}', 'client_secret=hunter2hunter2',
            'GET https://example.test/cb?code=one-time-code&state=x failed', 'contact person@example.test about it',
            'reading ' + home + '/someone/Desktop/project/file', 'blob ' + 'a1B2' * 12 + ' end',
        ]
        secrets = ['abc.def-ghi_jkl', 'dXNlcjpwYXNz', 'session=abcdef', 'a=1', jwt, jwt.split('.')[1], key, 'opaque-value-123',
                   'second-value-456', 'hunter2hunter2', 'one-time-code', 'person@example.test', 'someone', 'a1B2' * 12]
        text = '\n'.join(redact_log_text(case) for case in cases)
        for secret in secrets:
            self.assertNotIn(secret, text)
        self.assertIn('retry with token', text)
        self.assertIn('https://example.test/cb?[REDACTED]', text)
        self.assertIn(home + '/<user>/Desktop/project/file', text)

    def test_quoted_and_escaped_header_keys_lose_their_values_even_when_short(self):
        cases = [
            '{"Cookie": "sid=q1", "Accept": "text"}', '{"Set-Cookie":"a=b-9"}', '{"Authorization": "Basic Zm9vOmJhcg=="}',
            "{'Cookie': 'sid=q1', 'Authorization': 'Basic Zm9vOmJhcg=='}", "{b'Cookie': b'kv-9'}", "('set-cookie', 'kv-9')",
            '{\\"Cookie\\": \\"kv-9\\"}', '{"x-api-key": "kv-9"}', '{"Proxy-Authorization": "Basic kv-9"}',
            '{\\"access_token\\":\\"kv-9\\"}', "{'refresh_token': 'kv-9'}",
        ]
        for case in cases:
            with self.subTest(case):
                out = redact_log_text('headers ' + case)
                for value in ('sid=q1', 'a=b-9', 'Zm9vOmJhcg==', 'kv-9'):
                    self.assertNotIn(value, out)
                self.assertTrue(out.startswith('headers '))
        self.assertIn('headers', redact_log_text('headers {"Accept": "text/plain"}'))  # ordinary keys are left alone
        self.assertIn('text/plain', redact_log_text('headers {"Accept": "text/plain"}'))

    async def test_quoted_header_values_do_not_survive_chunk_splits_or_line_truncation(self):
        async def feed(stream):
            for piece in (b'{"Coo', b'kie": "sid=', b'q1"}\n', b"{'Set-Cook", b"ie': 'kv-", b"9'}\n",
                          b'{"Cookie": "sid=q1' + b'z' * 5000, b'"}\n', b'x' * 1990 + b'{"Cookie": "sid=q1"}\n'):
                stream.feed_data(piece); await asyncio.sleep(0)
        stderr = await self.drain(feed)
        joined = '\n'.join(stderr['tail'])
        self.assertEqual(stderr['lines'], 4)
        for value in ('sid=', 'q1', 'kv-', 'zzzzzz'):
            self.assertNotIn(value, joined)
        self.assertTrue(all(len(line) <= app_server.STDERR_LINE_CHARS + 3 for line in stderr['tail']))

    async def test_sensitive_values_lose_the_rest_of_the_line_at_any_escaping_depth_and_chunking(self):
        phrase = 'short ' + 'secret phrase'  # synthetic; assembled at runtime
        lines = [
            json.dumps({'message': json.dumps({'password': phrase})}),
            json.dumps({'password': 'short "secret phrase" tail'}),
            json.dumps({'outer': json.dumps({'message': json.dumps({'client_secret': phrase, 'n': 1})})}),
            "('access_token', '" + phrase + "')", 'refresh_token = "' + phrase + '"', "{b'api_key': b'" + phrase + "'}",
        ]
        for line in lines:
            with self.subTest(line):
                out = redact_log_text('ctx ' + line)
                self.assertNotIn('secret phrase', out); self.assertNotIn('phrase', out)
                self.assertTrue(out.startswith('ctx ') and out.endswith('[REDACTED]'))
        payload = ('\n'.join(lines) + '\n').encode()
        async def feed(stream):
            for start in range(0, len(payload), 7):
                stream.feed_data(payload[start:start + 7]); await asyncio.sleep(0)
        stderr = await self.drain(feed)
        self.assertEqual(stderr['lines'], len(lines))
        self.assertEqual(len(stderr['tail']), len(lines))
        self.assertNotIn('phrase', '\n'.join(stderr['tail']))
        self.assertIn('ordinary words stay', redact_log_text('ordinary words stay {"Accept": "text/plain"}'))

    async def drain(self, feeder):
        app = AppServer({})
        app.process = SimpleNamespace(stderr=asyncio.StreamReader())
        task = asyncio.create_task(app.drain_stderr())
        await feeder(app.process.stderr)
        app.process.stderr.feed_eof()
        await asyncio.wait_for(task, 5)
        return app.stderr

    async def test_tokens_split_across_reads_are_still_redacted(self):
        jwt, key = secret_samples()
        async def feed(stream):
            for piece in (b'Authorization: Bear', b'er part-one', b'-part-two\nnext token=' + jwt[:30].encode(), jwt[30:].encode() + b'\n'):
                stream.feed_data(piece); await asyncio.sleep(0)
        stderr = await self.drain(feed)
        joined = '\n'.join(stderr['tail'])
        for leaked in ('part-one', 'part-two', jwt[:30], jwt[30:]):
            self.assertNotIn(leaked, joined)
        self.assertEqual(stderr['lines'], 2)

    async def test_flood_and_giant_lines_are_drained_but_only_a_small_redacted_tail_is_kept(self):
        jwt, key = secret_samples()
        total = 0
        async def feed(stream):
            nonlocal total
            giant = b'x' * 1_000_000 + b' Bearer ' + jwt.encode()  # one 1 MB line with a credential far past the scan window
            chunks = [giant, b'\n'] + [(b'line %d ' % n) + b'y' * 500 + b'\n' for n in range(4000)]
            for chunk in chunks:
                total += len(chunk)
                for start in range(0, len(chunk), 65536):
                    stream.feed_data(chunk[start:start + 65536])
                await asyncio.sleep(0)
        stderr = await self.drain(feed)
        self.assertEqual(stderr['bytes'], total)
        self.assertEqual(stderr['lines'], 4001)
        self.assertLessEqual(len(stderr['tail']), app_server.STDERR_TAIL_LINES)
        self.assertTrue(all(len(line) <= app_server.STDERR_LINE_CHARS + 3 for line in stderr['tail']))
        self.assertNotIn(jwt, json.dumps(stderr))
        self.assertTrue(stderr['tail'][-1].startswith('line 3999 '))

    async def test_real_child_writing_megabytes_to_stderr_never_blocks_on_the_pipe(self):
        app = AppServer({})
        code = 'import sys; sys.stderr.write("warn " + "z" * 1000 + chr(10)); sys.stderr.write(("e" * 99 + chr(10)) * 30000)'
        app.process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', code, stdout=subprocess.DEVNULL,
                                                           stderr=asyncio.subprocess.PIPE)
        app.stderr_task = asyncio.create_task(app.drain_stderr())
        try:
            await asyncio.wait_for(app.process.wait(), 10)  # would hang if the pipe were not drained
            await asyncio.wait_for(app.stderr_task, 5)
        finally:
            if app.process.returncode is None:
                app.process.kill()
        self.assertGreater(app.stderr['bytes'], 3_000_000)
        self.assertEqual(app.stderr['lines'], 30001)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)


class FakeReply:
    def __init__(self, status=200, body=b'', headers=None, data=None):
        self.status, self.headers, self._body, self._data = status, headers or {}, body, data
        self.content = SimpleNamespace(iter_chunked=self._chunks)

    async def _chunks(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    async def json(self, content_type=None):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Raises:
    def __init__(self, exc):
        self.exc = exc

    async def __aenter__(self):
        raise self.exc

    async def __aexit__(self, *exc):
        return False


class FakeHttp:
    """`doh(now)` and `health(now)` return a FakeReply or an exception for the scripted time."""

    def __init__(self, clock, doh, health):
        self.clock, self.doh, self.health = clock, doh, health
        self.health_times, self.doh_calls, self.health_kwargs, self.timeouts, self.health_timeouts = [], [], [], [], []

    def get(self, url, **kwargs):
        self.timeouts.append((self.clock.now, kwargs['timeout'].total))
        if '/health/' in url:
            self.health_timeouts.append(kwargs['timeout'].total)
            self.health_times.append(self.clock.now); self.health_kwargs.append(kwargs)
            out = self.health(self.clock.now)
        else:
            self.doh_calls.append((url, kwargs.get('params')))
            out = self.doh(self.clock.now)
        if isinstance(out, tuple):  # (seconds the request takes, reply)
            self.clock.now += out[0]
            out = out[1]
        if isinstance(out, BaseException):
            if isinstance(out, TimeoutError):
                self.clock.now += phone_call.HEALTH_ATTEMPT_SECONDS  # a timed-out attempt consumes its bound
            return Raises(out)
        return out


def dns_error():
    key = SimpleNamespace(host=HOST, port=443, is_ssl=True, ssl=True)
    return aiohttp.ClientConnectorError(key, socket.gaierror(8, 'nodename nor servname provided'))


def refused_error():
    key = SimpleNamespace(host=HOST, port=443, is_ssl=True, ssl=True)
    return aiohttp.ClientConnectorError(key, ConnectionRefusedError(61, 'Connection refused'))


def doh_negative():
    return FakeReply(data={'Status': 3})


def doh_positive():
    return FakeReply(data={'Status': 0, 'Answer': [{'type': 1, 'data': '198.51.100.7'}]})


def healthy():
    return FakeReply(body=b'ready', headers={'X-Call-Health': phone_bridge.health_proof(NONCE)})


class TunnelReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def wait(self, doh, health, timeout=phone_call.TUNNEL_READY_SECONDS, **extra):
        clock = FakeClock(); http = FakeHttp(clock, lambda now: doh(now), lambda now: health(now))
        diagnostics = {}
        try:
            result = await wait_for_tunnel_health(http, URL, NONCE, timeout=timeout, diagnostics=diagnostics,
                                                  clock=clock, sleep=clock.sleep, **extra)
        except TunnelSetupError as exc:
            result = exc
        return result, diagnostics, http, clock

    async def test_publication_delayed_beyond_the_old_window_succeeds_within_the_new_budget(self):
        doh = lambda now: doh_positive() if now >= 75 else doh_negative()
        health = lambda now: healthy() if now >= 80 else dns_error()
        result, diagnostics, http, clock = await self.wait(doh, health)
        self.assertEqual(result, 200)
        self.assertTrue(diagnostics['public_dns_published'])
        self.assertGreaterEqual(diagnostics['public_dns_wait_seconds'], 75)
        self.assertEqual(diagnostics['ready_via'], 'dns_then_https')
        self.assertEqual((diagnostics['phase'], diagnostics['assigned_hostname']), ('public_ready', HOST))
        self.assertLess(clock.now, phone_call.TUNNEL_READY_SECONDS)
        # The previous 60-second budget fails the same script, and says it was DNS.
        result, diagnostics, *_ = await self.wait(doh, health, timeout=60)
        self.assertIsInstance(result, TunnelSetupError)
        self.assertEqual(result.reason, 'dns_publication_timeout')

    async def test_stale_public_dns_negative_does_not_veto_verified_https(self):
        health = lambda now: healthy() if now >= 14 else dns_error()
        result, diagnostics, http, clock = await self.wait(lambda now: doh_negative(), health)
        self.assertEqual(result, 200)
        self.assertEqual(diagnostics['ready_via'], 'https_despite_public_dns')
        self.assertNotIn('public_dns_published', diagnostics)
        self.assertGreaterEqual(min(http.health_times), phone_call.DNS_ONLY_SECONDS)  # no early local lookup
        self.assertEqual(diagnostics['public_dns_last'], {'dns.google': 'NXDOMAIN', 'cloudflare': 'NXDOMAIN'})

    async def test_one_negative_resolver_does_not_hide_a_positive_one(self):
        responses = iter([doh_negative(), doh_positive()] * 50)
        result, diagnostics, http, clock = await self.wait(lambda now: next(responses), lambda now: healthy())
        self.assertEqual(result, 200); self.assertTrue(diagnostics['public_dns_published'])
        self.assertEqual({url for url, _ in http.doh_calls}, {url for _, url in phone_call.DOH_RESOLVERS})

    async def test_only_the_assigned_hostname_is_sent_and_redirects_are_never_followed(self):
        result, diagnostics, http, clock = await self.wait(lambda now: doh_positive(), lambda now: healthy())
        self.assertTrue(all(params == {'name': HOST, 'type': 'A'} for _, params in http.doh_calls))
        self.assertTrue(all(kwargs.get('allow_redirects') is False and 'ssl' not in kwargs for kwargs in http.health_kwargs))
        self.assertNotIn(NONCE, json.dumps(diagnostics))

    async def test_wrong_redirected_or_unproven_health_responses_are_rejected_for_the_whole_budget(self):
        wrong = {
            'redirect': lambda now: FakeReply(302, headers={'Location': 'https://elsewhere.example/health/' + NONCE}),
            'unrelated_200': lambda now: FakeReply(body=b'ready'),  # right word, no proof from our process
            'wrong_body': lambda now: FakeReply(body=b'<html>welcome</html>', headers={'X-Call-Health': phone_bridge.health_proof(NONCE)}),
            'wrong_proof': lambda now: FakeReply(body=b'ready', headers={'X-Call-Health': phone_bridge.health_proof('o' * 43)}),
            'non_ascii_proof': lambda now: FakeReply(body=b'ready', headers={'X-Call-Health': 'malformé'}),
            'oversized': lambda now: FakeReply(body=b'ready' + b'0' * 10_000, headers={'X-Call-Health': phone_bridge.health_proof(NONCE)}),
        }
        for name, health in wrong.items():
            with self.subTest(name):
                result, diagnostics, http, clock = await self.wait(lambda now: doh_positive(), health, timeout=40)
                self.assertIsInstance(result, TunnelSetupError)
                self.assertEqual(result.reason, 'public_health_rejected')
                self.assertEqual(diagnostics['failure_reason'], 'public_health_rejected')
                self.assertGreater(len(http.health_times), 1)

    async def test_failures_are_classified_as_dns_or_http_and_stay_finite(self):
        scenarios = {
            # name: (doh, health, expected reason)
            'never_published': (lambda n: doh_negative(), lambda n: dns_error(), 'dns_publication_timeout'),
            'public_but_not_local': (lambda n: doh_positive(), lambda n: dns_error(), 'local_dns_resolution_timeout'),
            'unreachable': (lambda n: doh_positive(), lambda n: refused_error(), 'public_health_timeout'),
            'timeout': (lambda n: doh_positive(), lambda n: TimeoutError(), 'public_health_timeout'),
            'not_routed': (lambda n: doh_positive(), lambda n: FakeReply(404), 'public_health_timeout'),
            'tls': (lambda n: doh_positive(), lambda n: aiohttp.ClientConnectorCertificateError(
                SimpleNamespace(host=HOST, port=443, is_ssl=True, ssl=True), ValueError('bad certificate')), 'public_health_timeout'),
        }
        for name, (doh, health, reason) in scenarios.items():
            with self.subTest(name):
                result, diagnostics, http, clock = await self.wait(doh, health, timeout=30)
                self.assertIsInstance(result, TunnelSetupError)
                self.assertEqual(result.reason, reason)
                self.assertEqual(diagnostics['phase'], 'failed')
                self.assertLessEqual(clock.now, 30 + phone_call.HEALTH_ATTEMPT_SECONDS)  # finite, even with 3 s timeouts
                if http.health_times:
                    self.assertLess(len(http.health_times), 15)  # backs off instead of hammering
        self.assertEqual(diagnostics['last_health_verdict'], 'tls')
        result, diagnostics, *_ = await self.wait(lambda n: doh_positive(), lambda n: FakeReply(404), timeout=30)
        self.assertEqual(diagnostics['last_health_error_type'], 'HTTP404')

    async def test_lookup_that_outlives_the_total_budget_never_starts_or_accepts_a_probe(self):
        result, diagnostics, http, clock = await self.wait(lambda now: (0.04, doh_positive()), lambda now: healthy(), timeout=0.02)
        self.assertIsInstance(result, TunnelSetupError)
        self.assertEqual(http.health_times, [])
        self.assertNotIn('health_attempts', diagnostics)
        self.assertEqual(result.reason, 'public_health_timeout')  # public DNS answered; HTTPS never got time
        self.assertEqual(diagnostics['phase'], 'failed')

    async def test_health_answer_arriving_after_the_budget_is_not_accepted(self):
        result, diagnostics, http, clock = await self.wait(lambda now: doh_positive(), lambda now: (0.04, healthy()), timeout=0.02)
        self.assertIsInstance(result, TunnelSetupError)
        self.assertEqual(len(http.health_times), 1)
        self.assertEqual((result.reason, diagnostics['last_health_verdict']), ('public_health_timeout', 'timeout'))
        self.assertNotIn('ready_via', diagnostics)

    async def test_every_request_is_capped_by_the_remaining_total_budget(self):
        result, diagnostics, http, clock = await self.wait(lambda now: doh_negative(), lambda now: FakeReply(404), timeout=30)
        self.assertIsInstance(result, TunnelSetupError)
        self.assertGreater(len(http.timeouts), 10)
        for now, total in http.timeouts:
            self.assertLessEqual(total, phone_call.HEALTH_ATTEMPT_SECONDS)
            self.assertLessEqual(total, 30 - now + 1e-9)
        result, diagnostics, http, clock = await self.wait(lambda now: doh_negative(), lambda now: FakeReply(404), timeout=1.5)
        self.assertEqual(http.timeouts[0], (0, 1.5))  # a small budget shortens the first request too
        result, diagnostics, http, clock = await self.wait(lambda now: doh_negative(), lambda now: FakeReply(404), timeout=11)
        self.assertEqual(http.health_timeouts[0], 1)  # the first probe starts at 10 s with 1 s left and gets only that

    async def test_tunnel_process_exit_stops_the_wait_immediately(self):
        process = SimpleNamespace(returncode=1)
        result, diagnostics, http, clock = await self.wait(lambda n: doh_negative(), lambda n: dns_error(), process=process)
        self.assertEqual(result.reason, 'tunnel_exited_before_health')
        self.assertEqual(clock.now, 0)
        self.assertEqual(http.doh_calls, [])

    async def test_tunnel_exit_during_probe_rejects_even_a_valid_health_response(self):
        process = SimpleNamespace(returncode=None)

        def health(now):
            process.returncode = 1
            return healthy()

        result, diagnostics, http, _ = await self.wait(lambda now: doh_positive(), health, timeout=3, process=process)
        self.assertIsInstance(result, TunnelSetupError)
        self.assertEqual(result.reason, 'tunnel_exited_before_health')
        self.assertEqual(diagnostics['phase'], 'failed')
        self.assertNotIn('ready_via', diagnostics)
        self.assertEqual(len(http.health_times), 1)

    async def test_legacy_prepare_dial_uses_the_same_wait_and_never_reaches_the_session_start(self):
        before = AsyncMock(); diagnostics = {}
        with self.assertRaises(TunnelSetupError) as caught:
            await phone_call.prepare_dial(FakeHttp(FakeClock(), lambda n: doh_negative(), lambda n: dns_error()), URL, NONCE,
                                          before, diagnostics=diagnostics, process=SimpleNamespace(returncode=1))
        self.assertEqual(caught.exception.reason, 'tunnel_exited_before_health')
        before.assert_not_awaited()

    async def test_cancellation_propagates_from_the_wait(self):
        clock = FakeClock()
        async def slow_sleep(seconds):
            await asyncio.sleep(3600)
        http = FakeHttp(clock, lambda now: doh_negative(), lambda now: dns_error())
        task = asyncio.create_task(wait_for_tunnel_health(http, URL, NONCE, diagnostics={}, clock=clock, sleep=slow_sleep))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class HealthEndpointTests(unittest.IsolatedAsyncioTestCase):
    """Real loopback sockets: the probe and the owning process's health route agree, imposters do not pass."""

    async def probe(self, handler, path='/health/' + NONCE):
        async def serve(request):
            reply = handler(request)
            if asyncio.iscoroutine(reply):
                reply = await reply
            if isinstance(reply, web.HTTPException):
                raise reply
            return reply
        app = web.Application(); app.router.add_get('/health/{rest:.*}', serve)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            return await phone_call._probe_health(http, str(server.make_url('')).rstrip('/'), NONCE, 3)

    async def test_owner_route_is_accepted_and_imposters_are_not(self):
        owner = lambda request: phone_bridge.health_response(NONCE)
        self.assertEqual(await self.probe(owner), ('ready', None))
        self.assertEqual((await self.probe(lambda request: phone_bridge.health_response('o' * 43)))[0], 'invalid_response')
        self.assertEqual((await self.probe(lambda request: web.Response(text='ready')))[0], 'invalid_response')
        self.assertEqual((await self.probe(lambda request: web.Response(status=404)))[0], 'http_status')
        redirected = await self.probe(lambda request: web.HTTPFound('/health/' + NONCE))
        self.assertEqual(redirected[0], 'redirect')  # not followed, even to the same path

        async def endless(request):
            response = web.StreamResponse(headers={'X-Call-Health': phone_bridge.health_proof(NONCE)}); await response.prepare(request)
            try:
                for _ in range(200):
                    await response.write(b'ready' * 1000)
            except ConnectionResetError:  # the probe stopped reading, as it should
                pass
            return response
        self.assertEqual((await self.probe(endless))[0], 'invalid_response')  # body read is bounded

    async def test_sdk_public_app_serves_the_same_proof(self):
        with tempfile.TemporaryDirectory() as temp:
            phone = sdk_phone.SdkPhone(state_root=Path(temp) / 'state', output=Path(temp), request_id='health-test',
                account='AC' + '1' * 32, token='test-auth-token', credentials={'app_sid': 'AP' + '2' * 32, 'key_sid': 'SK' + '5' * 32, 'key_secret': 'x'},
                source='+15551112222', target=TARGET, adapter=Mock(), max_seconds=2700, ringing=60,
                voicemail_enabled=False, on_connected=AsyncMock(), on_voicemail=AsyncMock())
            try:
                async with TestServer(phone.public_app()) as server, aiohttp.ClientSession() as http:
                    self.assertEqual(await phone_call._probe_health(http, str(server.make_url('')).rstrip('/'), phone.nonce, 3), ('ready', None))
            finally:
                phone.wav_in.close(); phone.wav_out.close(); phone.events.close()


class PropagationTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_tunnel_failure_is_saved_and_uncertain_cleanup_keeps_admission_closed(self):
        for stage, uncertain in (('tunnel_health', False), ('tunnel_health', True), ('tunnel_start', True)):
            with self.subTest(stage=stage, uncertain=uncertain), tempfile.TemporaryDirectory() as temp:
                await self.check_sdk_tunnel_failure(Path(temp), stage, uncertain)

    async def check_sdk_tunnel_failure(self, temp, stage, uncertain):
        AC, AP = 'AC' + '1' * 32, 'AP' + '2' * 32
        root = temp / 'controller'; output = root / 'runs/tunnel-failure/evidence'; output.mkdir(parents=True)
        (root / '.state/plugin-requests').mkdir(parents=True)
        public = Mock(cleanup=AsyncMock())
        tunnel = Mock(returncode=None)
        drain = asyncio.create_task(asyncio.Event().wait())
        self.addCleanup(drain.cancel)

        async def wait():
            if uncertain:
                raise TimeoutError
            tunnel.returncode = 0
            return 0

        tunnel.wait = AsyncMock(side_effect=wait)
        if uncertain:
            tunnel.terminate.side_effect = ProcessLookupError

        async def start(port, diagnostics, on_started):
            if stage == 'tunnel_start':
                diagnostics.update(phase='failed', failure_reason='tunnel_registration_timeout',
                                   tunnel_cleanup_error_type='TimeoutError')
                raise TunnelSetupError('tunnel_registration_timeout')
            return tunnel, drain, URL

        async def failing_health(http, url, nonce, diagnostics=None, process=None):
            diagnostics.update(assigned_hostname=HOST, phase='failed', failure_reason='dns_publication_timeout')
            self.assertIs(process, tunnel)
            raise TunnelSetupError('dns_publication_timeout')

        class API:
            def __init__(self, *args): pass
            async def request(self, method, resource, data=None, params=None): return {'sid': AP, 'account_sid': AC}

        before = AsyncMock(); adapter = Mock(); adapter.peer.close = AsyncMock()
        with patch.object(sdk_phone, 'ROOT', root), patch.object(sdk_phone, 'CallAPI', API), \
                patch.object(sdk_phone, 'listen', AsyncMock(return_value=(public, 12345))), \
                patch.object(sdk_phone, 'start_tunnel', start), \
                patch.object(sdk_phone, 'wait_for_tunnel_health', failing_health), \
                patch.dict('os.environ', {'TWILIO_ACCOUNT_SID': AC, 'TWILIO_AUTH_TOKEN': 'test', 'TWILIO_FROM_NUMBER': '+15551112222'}):
            await sdk_phone.run(adapter=adapter, credentials={'app_sid': AP}, output_dir=output, target=TARGET,
                on_connected=AsyncMock(), on_voicemail=AsyncMock(), before_dial=before,
                stop_event=asyncio.Event(), before_human_drain=AsyncMock())
        saved = json.loads((output / 'phone-summary.json').read_text())
        self.assertEqual(saved['status'], 'failed')
        reason = 'tunnel_registration_timeout' if stage == 'tunnel_start' else 'dns_publication_timeout'
        self.assertEqual({k: saved['failure'][k] for k in ('stage', 'error_type', 'reason')},
                         {'stage': stage, 'error_type': 'TunnelSetupError', 'reason': reason})
        self.assertEqual(saved['local_resources_stopped'], not uncertain)
        self.assertEqual(saved['sdk_safe_before_phone_leg'], not uncertain)
        self.assertEqual(saved['admission_restored'], not uncertain)
        self.assertFalse(saved['phone_dial_returned'])
        self.assertEqual(saved['sdk_leg_states'], [])
        expected_errors = [
            {'stage': 'callback_tunnel', 'type': 'TimeoutError'},
            {'stage': 'admission_restore', 'type': 'RuntimeError'},
        ] if uncertain else []
        self.assertEqual(saved['cleanup_errors'], expected_errors)
        if stage == 'tunnel_health':
            self.assertEqual(saved['tunnel_diagnostics']['assigned_hostname'], HOST)
            tunnel.terminate.assert_called_once_with()
            self.assertTrue(drain.cancelled())
        before.assert_not_awaited()

    async def test_media_streams_dns_failure_survives_tunnel_cleanup(self):
        for wait_times_out in (False, True):
            with self.subTest(wait_times_out=wait_times_out), tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / 'evidence'
                failure = TunnelSetupError('dns_publication_timeout')
                bridge = Mock(nonce=NONCE, answered_by=None)
                bridge.prepare = AsyncMock(return_value=12345)
                bridge.close = AsyncMock()
                bridge.delivery.return_value = {}
                process = Mock(returncode=None)

                async def wait():
                    if wait_times_out:
                        raise TimeoutError
                    process.returncode = 0
                    return 0

                process.wait = AsyncMock(side_effect=wait)
                if not wait_times_out:
                    process.terminate.side_effect = ProcessLookupError
                drain = asyncio.create_task(asyncio.Event().wait())
                self.addCleanup(drain.cancel)

                async def failing_health(http, url, nonce, diagnostics=None, process=None):
                    diagnostics.update(assigned_hostname=HOST, phase='failed', failure_reason=failure.reason)
                    raise failure

                session = AsyncMock()
                http = session.__aenter__.return_value
                before_dial = AsyncMock()
                env = {'TWILIO_ACCOUNT_SID': 'AC' + '1' * 32, 'TWILIO_AUTH_TOKEN': 'test'}
                with patch.object(phone_call, 'preflight'), patch.dict(os.environ, env, clear=True), \
                        patch.object(phone_call, 'PhoneBridge', return_value=bridge), \
                        patch.object(phone_call, 'start_tunnel', AsyncMock(return_value=(process, drain, URL))), \
                        patch.object(phone_call, 'wait_for_tunnel_health', failing_health), \
                        patch.object(phone_call.aiohttp, 'ClientSession', return_value=session), \
                        patch.object(phone_call.asyncio, 'wait_for', wraps=asyncio.wait_for) as bounded_wait:
                    with self.assertRaises(TunnelSetupError) as raised:
                        await phone_call.run(room_url='ws://localhost', room_token='test', output_dir=output,
                                             target=TARGET, before_dial=before_dial)
                self.assertIs(raised.exception, failure)
                saved = json.loads((output / 'phone-summary.json').read_text())
                self.assertEqual(saved['status'], 'failed')
                self.assertEqual(saved['setup_failure_reason'], 'dns_publication_timeout')
                self.assertEqual(saved['tunnel_diagnostics'], {
                    'assigned_hostname': HOST, 'phase': 'failed', 'failure_reason': 'dns_publication_timeout',
                })
                if wait_times_out:
                    process.kill.assert_called_once_with()
                    self.assertEqual(saved['tunnel_cleanup_error_type'], 'TimeoutError')
                    self.assertEqual([call.args[1] for call in bounded_wait.call_args_list], [3, 3])
                else:
                    process.kill.assert_not_called()
                    self.assertNotIn('tunnel_cleanup_error_type', saved)
                    self.assertEqual([call.args[1] for call in bounded_wait.call_args_list], [3])
                self.assertTrue(drain.cancelled())
                bridge.close.assert_awaited_once()
                before_dial.assert_not_awaited()
                http.post.assert_not_called()

    async def conduct_startup_failure(self, temp, cleanup_noise=False, transport='sdk', realtime_denied=False):
        """Real conduct() and AppServer with fake transport and process boundaries."""
        jwt, key = secret_samples()
        process = FakeProcess(stderr=('Authorization: Bearer ' + jwt + '\nsession start waiting\n').encode())
        if realtime_denied:
            standard, holder = standard_server(AppServer({}))
            holder['process'] = process

            def handle(message):
                method = message['method']
                if method == 'thread/realtime/start':
                    for thread_id, detail in (
                        ('another-thread', 'unauthorized'),
                        ('thread-1', 'permission denied: private provider details'),
                        ('thread-1', 'rate limit'),
                    ):
                        process.emit({'method': 'thread/realtime/error',
                                      'params': {'threadId': thread_id, 'message': detail}})
                    return  # The start RPC never acknowledges.
                if method == 'thread/realtime/stop':
                    process.emit({'id': message['id'], 'result': {}})
                    process.emit({'method': 'thread/realtime/closed', 'params': {'threadId': 'thread-1'}})
                    return
                standard(message)

            process.handler = handle
        listeners = SimpleNamespace(on=lambda *_: (lambda fn: fn))
        adapter = SimpleNamespace(input_ready=asyncio.Event(), peer=SimpleNamespace(channel=listeners, connection=listeners,
                                  emit_pcm=None, offer=AsyncMock(return_value='fixture-sdp'), close=AsyncMock()),
                                  close=AsyncMock(side_effect=RuntimeError('cleanup noise') if cleanup_noise else None),
                                  connect=AsyncMock(), disclose=AsyncMock(), provider_audio=AsyncMock(), seal_output=Mock())
        async def fake_sdk_run(**kwargs):
            summary = {'transport': 'sdk', 'status': 'failed', 'tunnel_diagnostics': {'assigned_hostname': HOST, 'phase': 'public_ready'}}
            try:
                await kwargs['before_dial']()
            except BaseException as exc:  # what sdk_phone.run records for any pre-dial failure
                summary['failure'] = {'stage': 'live_session_startup', 'error_type': type(exc).__name__, 'reason': phone_call.failure_reason(exc)}
            (kwargs['output_dir'] / 'phone-summary.json').write_text(json.dumps(summary))
            return {}
        async def fake_media_streams_run(**kwargs):
            await kwargs['before_dial']()  # phone_call.run propagates the startup error

        evidence = Path(temp) / 'evidence'
        room = contextlib.nullcontext(('ws://localhost', lambda identity: identity))
        with patch('phone_call.preflight'), spawn(process), \
                patch.multiple(app_server, INITIALIZE_TIMEOUT_SECONDS=0.05, REALTIME_START_TIMEOUT_SECONDS=0.08), \
                patch('sdk_adapter.SdkAdapter', return_value=adapter), patch.object(sdk_phone, 'run', fake_sdk_run), \
                patch.object(voice_session, 'RoomAdapter', return_value=adapter), \
                patch.object(voice_session, 'local_room', return_value=room), \
                patch.object(phone_call, 'run', fake_media_streams_run):
            await voice_session.conduct(evidence, Path(temp) / 'dial.slot', '+15551112222', TARGET, 'Build',
                settings={'phone_transport': transport, 'spoken_disclosure': False}, briefing='The build finished.')
        self.assertFalse((Path(temp) / 'dial.slot').exists())
        return json.loads((evidence / 'result.json').read_text()), jwt

    async def test_startup_timeout_survives_cleanup_and_reaches_the_saved_result(self):
        with tempfile.TemporaryDirectory() as temp:
            result, jwt = await self.conduct_startup_failure(temp, cleanup_noise=True)
        self.assertEqual(result['checkin_status'], 'partial_or_failed')
        self.assertNotIn('provider_error_category', result)  # the cleanup EOF did not become the diagnosis
        self.assertEqual(result['failure_origin'], {'stage': 'live_session_startup', 'error_type': 'AppServerError', 'reason': 'app_server_initialize_timeout'})
        self.assertEqual((result['app_server_failure']['stage'], result['app_server_failure']['rpc']), ('initialize', 'initialize'))
        self.assertEqual(result['cleanup_errors'], [{'stage': 'adapter', 'type': 'RuntimeError'}])
        self.assertEqual(result['app_server_exit_code'], 0)
        self.assertEqual(result['tunnel']['assigned_hostname'], HOST)
        self.assertNotIn(jwt, json.dumps(result))
        self.assertIn('session start waiting', result['app_server_stderr']['tail'])
        self.assertIn('Authorization: [REDACTED]', result['app_server_stderr']['tail'])

    async def test_media_streams_receipt_keeps_the_startup_stage_after_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            result, _ = await self.conduct_startup_failure(temp, transport='media_streams')
        receipt, *_ = await self.receipt_for(result)
        self.assertEqual(receipt['status'], 'partial_or_failed')
        self.assertIsNone(receipt['call_id'])
        self.assertEqual(receipt['transport'], 'media_streams')
        self.assertEqual(receipt['failure'], 'app_server_initialize_timeout')
        self.assertEqual(receipt['failure_stage'], 'initialize')
        self.assertEqual(receipt['startup_failure']['stage'], 'initialize')
        self.assertEqual(result['app_server_exit_code'], 0)

    async def receipt_for(self, result):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        run = Path(temp.name) / 'runs/startup-receipt'; evidence = run / 'evidence'; evidence.mkdir(parents=True)
        request = {'request_id': 'startup-receipt', 'focus': 'Test', 'briefing': 'Known fact.'}
        (run / 'request.json').write_text(json.dumps(request))
        (run / 'destination.json').write_text(json.dumps({'request_id': 'startup-receipt', 'number': TARGET, 'name': None, 'source': 'configured_default'}))
        (evidence / 'result.json').write_text(json.dumps(result))
        (evidence / 'phone-summary.json').write_text(json.dumps({
            'transport': result.get('phone_transport', 'sdk'), 'request_id': 'startup-receipt',
        }))
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in evidence.iterdir()}
        receipt = call_runner.receipt(run, request)
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in evidence.iterdir()})  # read-only
        return receipt, run, request, Path(temp.name)

    async def test_receipt_reports_the_original_failure_and_is_not_successful(self):
        with tempfile.TemporaryDirectory() as temp:
            result, _ = await self.conduct_startup_failure(temp)
        receipt, *_ = await self.receipt_for({**result, 'phone_transport': 'sdk'})
        self.assertEqual(receipt['status'], 'partial_or_failed'); self.assertIsNone(receipt['call_id'])
        self.assertEqual(receipt['failure'], 'app_server_initialize_timeout')
        self.assertEqual(receipt['failure_stage'], 'live_session_startup')
        self.assertEqual(receipt['startup_failure']['rpc'], 'initialize')
        self.assertEqual(receipt['tunnel']['assigned_hostname'], HOST)
        self.assertEqual(receipt['request_id'], 'startup-receipt')  # identity unchanged
        self.assertNotIn('Bearer', json.dumps(receipt))

    async def test_provider_error_during_pending_realtime_start_survives_in_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            result, _ = await self.conduct_startup_failure(temp, realtime_denied=True)
        receipt, *_ = await self.receipt_for(result)
        self.assertEqual(receipt['status'], 'partial_or_failed')
        self.assertEqual(receipt['failure'], 'provider_realtime_error')
        self.assertEqual(receipt['failure_stage'], 'live_session_startup')
        self.assertEqual(receipt['startup_failure'], {
            'stage': 'realtime_start', 'error_type': 'provider_error',
            'rpc': 'thread/realtime/start', 'category': 'permission',
        })
        self.assertEqual(result['provider_error_category'], 'permission')
        self.assertNotIn('private provider details', json.dumps(receipt))

    async def test_older_saved_results_read_exactly_as_before(self):
        old = {'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': [],
               'provider_error_category': 'app_server_stream_closed', 'failure_type': 'TimeoutError'}
        receipt, *_ = await self.receipt_for(old)
        self.assertEqual(receipt['failure'], 'TimeoutError')
        for key in ('failure_stage', 'startup_failure', 'tunnel', 'app_server_stderr'):
            self.assertNotIn(key, receipt)
        receipt, *_ = await self.receipt_for({k: v for k, v in old.items() if k != 'failure_type'})
        self.assertEqual(receipt['failure'], 'app_server_stream_closed')

    async def test_legacy_receipt_shape_is_exactly_the_original_key_set(self):
        legacy_keys = {'request_id', 'focus', 'briefing', 'destination_last4', 'status', 'call_id', 'carrier_status', 'duration_seconds',
                       'voice_authentication', 'ended_by', 'failure', 'turns', 'backend_profile', 'backend_turns_completed', 'answered_by',
                       'delivery', 'transport', 'parent_call_id', 'child_call_id', 'physical_calls_terminal', 'local_resources_stopped',
                       'admission_restored', 'sdk_leg_states', 'phone_dial_returned', 'sdk_safe_before_phone_leg', 'evidence_path'}
        for result in ({'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': []},
                       {'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': [], 'failure_type': 'TimeoutError',
                        'provider_error_category': 'app_server_stream_closed', 'rpc_error': {'method': 'x'}}):
            receipt, *_ = await self.receipt_for(result)
            self.assertEqual(set(receipt), legacy_keys)  # no added key, not even a null one


if __name__ == '__main__':
    unittest.main()
