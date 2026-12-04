"""Offline coverage of named callback startup, routing and recovery."""
import asyncio
import contextlib
import io
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import call_runner
import phone_call
import sdk_phone
import sdk_recovery

HOST = 'callback.example.test'
URL = 'https://' + HOST
QUICK = 'https://synthetic.trycloudflare.com'
PORT = 18761
RUN_ID = 'a' * 32
TOKEN_SENTINEL = 'fixture-only'
TARGET = '+12025550101'
ENV = {'TWILIO_ACCOUNT_SID': 'AC' + '1' * 32, 'TWILIO_AUTH_TOKEN': 'synthetic', 'TWILIO_FROM_NUMBER': TARGET}


class CallbackTunnelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / '.state'
        self.directory = self.state / 'callback-tunnel'
        self.config = self.directory / 'config.json'
        self.token = self.directory / 'token'

    def configure(self, port=PORT):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({'hostname': HOST, 'port': port}))
        self.token.write_text(TOKEN_SENTINEL)
        self.token.chmod(0o600)

    def test_config_absence_is_portable_and_invalid_config_fails_closed(self):
        self.assertIsNone(phone_call.load_callback_tunnel(self.state))
        self.configure()
        callback = phone_call.load_callback_tunnel(self.state)
        self.assertEqual((callback.public_url, callback.port, callback.token_file), (URL, PORT, self.token))
        for invalid in ('{', 'null', '{"hostname":"other.test"}', '{"hostname":"https://other.test","port":100}',
                        '{"hostname":"127.0.0.1","port":100}', '{"hostname":"other.test","port":true}'):
            with self.subTest(config=invalid):
                self.config.write_text(invalid)
                with self.assertRaisesRegex(phone_call.TunnelSetupError, '^callback_tunnel_config_invalid$'):
                    phone_call.load_callback_tunnel(self.state)

    def test_configured_token_must_be_private_regular_and_present(self):
        self.configure()
        self.token.chmod(0o644)
        with self.assertRaisesRegex(phone_call.TunnelSetupError, '^callback_tunnel_token_unusable$'):
            phone_call.load_callback_tunnel(self.state)
        self.token.unlink()
        with self.assertRaisesRegex(phone_call.TunnelSetupError, '^callback_tunnel_token_unusable$'):
            phone_call.load_callback_tunnel(self.state)
        self.token.touch(mode=0o600)
        with self.assertRaisesRegex(phone_call.TunnelSetupError, '^callback_tunnel_token_unusable$'):
            phone_call.load_callback_tunnel(self.state)
        self.token.unlink()
        self.token.symlink_to(self.config)
        with self.assertRaisesRegex(phone_call.TunnelSetupError, '^callback_tunnel_token_unusable$'):
            phone_call.load_callback_tunnel(self.state)

    async def test_named_command_waits_for_edge_without_using_quick_banner(self):
        self.configure()
        callback = phone_call.load_callback_tunnel(self.state)
        process = SimpleNamespace(stderr=asyncio.StreamReader())
        diagnostics = {}
        started = asyncio.Event()
        with patch.object(phone_call.shutil, 'which', return_value='/bin/cloudflared'), \
                patch.object(phone_call.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            opening = asyncio.create_task(phone_call.start_tunnel(
                PORT, diagnostics, on_started=lambda _: started.set(), callback=callback, run_id=RUN_ID))
            await asyncio.wait_for(started.wait(), 1)
            process.stderr.feed_data(f'INF | {QUICK} |\n'.encode())
            await asyncio.sleep(0)
            self.assertFalse(opening.done())
            process.stderr.feed_data(b'INF Registered tunnel connection\n')
            child, reader, origin = await asyncio.wait_for(opening, 1)
            process.stderr.feed_eof()
            await reader
        self.assertIs(child, process)
        self.assertEqual(origin, URL)
        self.assertEqual(diagnostics['phase'], 'edge_registered')
        self.assertNotIn('url_from_creation_banner', diagnostics)
        args = spawn.call_args.args
        self.assertEqual(args[-5:], ('--tag', 'callback-run='+RUN_ID, 'run', '--token-file', str(self.token)))
        self.assertNotIn('--url', args)
        self.assertNotIn('--token', args)
        self.assertNotIn(TOKEN_SENTINEL, str(spawn.call_args))

    async def test_quick_mode_still_uses_provider_assigned_banner(self):
        process = SimpleNamespace(stderr=asyncio.StreamReader())
        process.stderr.feed_data(f'INF | {QUICK} |\nINF Registered tunnel connection\n'.encode())
        process.stderr.feed_eof()
        with patch.object(phone_call.shutil, 'which', return_value='/bin/cloudflared'), \
                patch.object(phone_call.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            _, reader, origin = await phone_call.start_tunnel(PORT)
            await reader
        self.assertEqual(origin, QUICK)
        self.assertIn('--url', spawn.call_args.args)
        self.assertNotIn('--token-file', spawn.call_args.args)

    async def test_tunnel_must_be_live_when_named_https_proof_returns(self):
        process = SimpleNamespace(returncode=None)

        async def proof(http, origin, nonce, budget):
            self.assertEqual((origin, nonce), (URL, 'n' * 32))
            process.returncode = 1
            return 'ready', None

        with patch.object(phone_call, '_public_dns', AsyncMock(return_value=True)), \
                patch.object(phone_call, '_probe_health', proof):
            with self.assertRaisesRegex(phone_call.TunnelSetupError, '^tunnel_exited_before_health$'):
                await phone_call.wait_for_tunnel_health(Mock(), URL, 'n' * 32, process=process)

    def test_legacy_media_streams_and_amd_accept_only_quick_tunnel_origin(self):
        nonce = 'n' * 32
        data = phone_call.call_parameters(QUICK, nonce, TARGET, target=TARGET)
        self.assertIn('wss://' + QUICK[8:] + '/media/' + nonce, data['Twiml'])
        self.assertEqual(data['StatusCallback'], QUICK+'/status/'+nonce)
        amd = phone_call.call_parameters(QUICK, nonce, TARGET, target=TARGET, voicemail_enabled=True)
        self.assertEqual(amd['Url'], QUICK+'/answer/'+nonce)
        with self.assertRaisesRegex(ValueError, 'Only the ephemeral Cloudflare tunnel is permitted'):
            phone_call.call_parameters(URL, nonce, TARGET, target=TARGET)

    async def test_fixed_port_collision_restores_sdk_admission_without_tunnel_or_dial(self):
        output = self.root / 'runs' / 'fixed-port-collision' / 'evidence'
        output.mkdir(parents=True)
        (self.state / 'plugin-requests').mkdir(parents=True)
        gate = self.state / 'plugin/dial-enabled'
        gate.parent.mkdir()
        gate.write_bytes(b'gate')
        adapter = Mock()
        adapter.peer.close = AsyncMock()
        before = AsyncMock()
        with socket.socket() as blocker:
            blocker.bind(('127.0.0.1', 0))
            blocker.listen()
            self.configure(blocker.getsockname()[1])
            with patch.dict('os.environ', ENV), patch.object(sdk_phone, 'ROOT', self.root), \
                    patch.object(sdk_phone, 'start_tunnel', AsyncMock()) as spawn, \
                    patch.object(sdk_phone.SdkPhone, 'start_renderer', AsyncMock()) as renderer:
                summary = await sdk_phone.run(adapter=adapter, credentials={'app_sid': 'AP' + '2' * 32},
                    output_dir=output, target=TARGET, on_connected=AsyncMock(), on_voicemail=AsyncMock(),
                    before_dial=before, stop_event=asyncio.Event(), before_human_drain=AsyncMock())
        self.assertEqual(summary['failure']['stage'], 'callback_server')
        self.assertEqual(summary['failure']['reason'], 'callback_port_in_use')
        self.assertEqual(summary['cleanup_errors'], [])
        self.assertTrue(summary['sdk_safe_before_phone_leg'] and summary['admission_restored'])
        self.assertEqual(gate.read_bytes(), b'gate')
        self.assertFalse((self.state / 'sdk-transport/active.json').exists())
        for operation in (spawn, renderer, before):
            operation.assert_not_awaited()

    async def test_named_sdk_wires_fixed_port_proof_provider_route_renderer_and_cleanup(self):
        output = self.root / 'runs' / 'named-sdk' / 'evidence'
        output.mkdir(parents=True)
        (self.state / 'plugin-requests').mkdir(parents=True)
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        self.configure(port)
        adapter = Mock()
        adapter.peer.close = AsyncMock()
        app_sid = 'AP' + '2' * 32
        order = []
        routes = []
        child = SimpleNamespace(pid=314, returncode=None, stderr=asyncio.StreamReader(), wait=AsyncMock())

        def stop():
            child.returncode = 0
            child.stderr.feed_eof()

        child.terminate = Mock(side_effect=stop)
        child.stderr.feed_data(f'INF | {QUICK} |\nINF Registered tunnel connection\n'.encode())

        async def probe(http, origin, nonce, budget):
            order.append('proof')
            self.assertEqual(origin, URL)
            return await probe_health(http, f'http://127.0.0.1:{port}', nonce, budget)

        async def provider(method, resource, data=None):
            self.assertEqual(resource, 'Applications/' + app_sid)
            order.append(method)
            routes.append(data)
            return {'sid': app_sid, 'account_sid': ENV['TWILIO_ACCOUNT_SID']}

        async def render(_bridge):
            order.append('renderer')

        async def before():
            order.append('dial_gate')
            # Exercise the actual callback handler through the loopback server. The signed URL
            # must be the named public URL even though cloudflared forwards over local HTTP.
            path = '/voice/' + adapter.bridge.nonce
            body = {'AccountSid': ENV['TWILIO_ACCOUNT_SID']}
            async with aiohttp.ClientSession() as http:
                for origin, expected in ((QUICK, 403), (URL, 200)):
                    signed = sdk_phone.signature(ENV['TWILIO_AUTH_TOKEN'], origin + path, body)
                    async with http.post(f'http://127.0.0.1:{port}' + path, data=body,
                                         headers={'X-Twilio-Signature': signed}) as response:
                        self.assertEqual(response.status, expected)
                        if expected == 200:
                            self.assertEqual(await response.text(), '<Response><Hangup/></Response>')
            raise RuntimeError('offline_test_stop')

        probe_health = phone_call._probe_health
        with patch.dict('os.environ', ENV), patch.object(sdk_phone, 'ROOT', self.root), \
                patch.object(phone_call.shutil, 'which', return_value='/bin/cloudflared'), \
                patch.object(phone_call.asyncio, 'create_subprocess_exec', AsyncMock(return_value=child)), \
                patch.object(phone_call, '_public_dns', AsyncMock(return_value=True)), \
                patch.object(phone_call, '_probe_health', probe), \
                patch.object(sdk_phone, 'CallAPI', return_value=SimpleNamespace(request=provider)), \
                patch.object(sdk_phone.SdkPhone, 'start_renderer', render):
            summary = await sdk_phone.run(adapter=adapter, credentials={'app_sid': app_sid},
                output_dir=output, target=TARGET, on_connected=AsyncMock(), on_voicemail=AsyncMock(),
                before_dial=before, stop_event=asyncio.Event(), before_human_drain=AsyncMock())

        self.assertEqual(order, ['proof', 'GET', 'POST', 'renderer', 'dial_gate', 'POST'])
        self.assertEqual(summary['failure']['reason'], 'offline_test_stop')
        self.assertTrue(summary['sdk_safe_before_phone_leg'] and summary['admission_restored'])
        self.assertEqual(summary['tunnel_diagnostics']['phase'], 'public_ready')
        nonce = adapter.bridge.nonce
        self.assertEqual(routes[1], {'VoiceUrl': URL+'/voice/'+nonce, 'VoiceMethod': 'POST',
            'StatusCallback': URL+'/parent/'+nonce, 'StatusCallbackMethod': 'POST'})
        self.assertEqual(routes[2], {'VoiceUrl': '', 'StatusCallback': ''})
        state = json.loads((output / 'sdk-state.json').read_text())
        self.assertEqual((state['tunnel_mode'], state['tunnel_pid'], state['tunnel_port']), ('named', 314, port))
        self.assertRegex(state['tunnel_run_id'], r'^[0-9a-f]{32}$')
        child.terminate.assert_called_once()
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(('127.0.0.1', port))

    def test_diagnose_reports_mode_and_rejects_invalid_sdk_config(self):
        config = {'phone_transport': 'sdk', 'keychain_account': 'test', 'to_number': TARGET}
        version = SimpleNamespace(stdout='codex-cli 0.160.0', stderr='', returncode=0)
        login = SimpleNamespace(stdout='ChatGPT', stderr='', returncode=0)

        def diagnose():
            output = io.StringIO()
            with patch.object(sys, 'argv', ['run', 'diagnose']), contextlib.redirect_stdout(output):
                call_runner.main()
            self.assertNotIn(TOKEN_SENTINEL, output.getvalue())
            return json.loads(output.getvalue())

        with patch.object(call_runner, 'STATE', self.state), \
                patch.object(call_runner, 'load_config', return_value=config), \
                patch.object(call_runner, 'read_keychain', return_value='test'), \
                patch.object(call_runner.shutil, 'which', return_value='/bin/codex'), \
                patch.object(call_runner.subprocess, 'run', side_effect=[version, login] * 4), \
                patch('sdk_installation.sdk_readiness', return_value={'ready': True}), \
                patch('sdk_installation.load_credentials'), \
                patch.object(call_runner, 'place_call', AsyncMock()) as dial:
            self.assertEqual(diagnose()['callback_tunnel_mode'], 'quick')
            self.configure()
            self.assertEqual(diagnose()['callback_tunnel_mode'], 'named')
            self.token.chmod(0o644)
            self.assertEqual(diagnose(), {'status': 'rejected', 'reason': 'callback_tunnel_token_unusable'})
            config['phone_transport'] = 'media_streams'
            self.assertEqual(diagnose()['callback_tunnel_mode'], 'quick')
            dial.assert_not_awaited()

    async def test_recovery_distinguishes_named_child_and_historical_quick_child(self):
        with patch.object(sdk_recovery, 'stop_recorded', AsyncMock()) as stop:
            await sdk_recovery.stop_callback_tunnel(self.state, {'tunnel_pid': 123, 'tunnel_port': PORT})
            stop.assert_awaited_once_with(123, 'cloudflared', f'--url http://127.0.0.1:{PORT}')
            stop.reset_mock()
            await sdk_recovery.stop_callback_tunnel(self.state, {
                'tunnel_pid': 456, 'tunnel_mode': 'named', 'tunnel_run_id': RUN_ID})
            stop.assert_awaited_once_with(456, 'cloudflared', '--tag callback-run=' + RUN_ID + ' ',
                                          'run --token-file ' + str(self.token))
            stop.reset_mock()
            with self.assertRaisesRegex(RuntimeError, '^invalid_recorded_tunnel_run_id$'):
                await sdk_recovery.stop_callback_tunnel(self.state, {'tunnel_pid': 456, 'tunnel_mode': 'named'})
            stop.assert_not_awaited()
