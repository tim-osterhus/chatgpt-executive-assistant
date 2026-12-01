"""Startup/tunnel failure facts reach the MCP-visible receipt; older receipts are unchanged. Offline only.

Needs the MCP SDK, which lives in the plugin environment (the call runtime tests cover the rest).
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
try:
    import calling_mcp as mcp
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise
    raise unittest.SkipTest("Optional MCP tests require the plugin environment") from exc
from call_runner import receipt  # noqa: E402

REQUEST = {'request_id': 'startup-mcp', 'focus': 'Test', 'briefing': 'Known fact.'}
FAILED = {
    'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': [], 'failure_type': 'TimeoutError',
    'provider_error_category': 'app_server_stream_closed',
    'failure_origin': {'stage': 'live_session_startup', 'error_type': 'AppServerError', 'reason': 'app_server_initialize_timeout'},
    'app_server_failure': {'stage': 'initialize', 'error_type': 'TimeoutError', 'rpc': 'initialize', 'timeout_seconds': 20, 'elapsed_seconds': 20.01},
    'tunnel': {'assigned_hostname': 'quiet-example-host.trycloudflare.com', 'phase': 'public_ready', 'secret_looking_extra': 'dropped'},
}


class StartupReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup); self.root = Path(self.temp.name)
        self.ledger = self.root / 'ledger' / REQUEST['request_id']; self.ledger.mkdir(parents=True)
        self.run = self.root / '.state/runs/startup-mcp'; self.output = self.run / 'evidence'; self.output.mkdir(parents=True)
        (self.run / 'request.json').write_text(json.dumps(REQUEST)); (self.ledger / 'request.json').write_text(json.dumps(REQUEST))

    def status(self, result):
        (self.output / 'result.json').write_text(json.dumps(result))
        # What sdk_phone.run saves after a safe pre-dial abort.
        (self.output / 'phone-summary.json').write_text(json.dumps({
            'transport': 'sdk', 'request_id': 'startup-mcp', 'status': 'failed', 'sdk_leg_states': [], 'physical_calls_terminal': True,
            'local_resources_stopped': True, 'admission_restored': True, 'sdk_safe_before_phone_leg': True, 'phone_dial_returned': False}))
        with patch.object(mcp, 'ROOT', self.root), patch.object(mcp, 'LEDGER', self.ledger.parent):
            return mcp.get_call_status(REQUEST['request_id']), receipt(self.run, REQUEST)

    def test_pre_dial_startup_failure_is_terminal_and_explains_itself(self):
        saved, runner = self.status(FAILED)
        self.assertEqual((saved['status'], saved['failure'], saved['failure_stage']),
                         ('partial_or_failed', 'app_server_initialize_timeout', 'live_session_startup'))
        self.assertEqual(saved['startup_failure']['rpc'], 'initialize')
        self.assertEqual(saved['tunnel'], {'assigned_hostname': 'quiet-example-host.trycloudflare.com', 'phase': 'public_ready'})
        self.assertIsNone(saved.get('call_id'))
        self.assertEqual(saved['request_id'], 'startup-mcp')

    def test_sdk_startup_failure_without_reason_reports_exception_class(self):
        result = {
            'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': [],
            'failure_origin': {'stage': 'live_session_startup', 'error_type': 'PermissionError', 'reason': None},
        }
        saved, runner = self.status(result)
        for receipt in (saved, runner):
            self.assertEqual((receipt['status'], receipt['failure'], receipt['failure_stage']),
                             ('partial_or_failed', 'PermissionError', 'live_session_startup'))
            self.assertEqual(receipt['request_id'], REQUEST['request_id'])
            self.assertIsNone(receipt['call_id'])

        result['failure_origin'].update(error_type='PermissionError: private details', reason='private reason text')
        saved, runner = self.status(result)
        self.assertIsNone(saved['failure'])
        self.assertIsNone(runner['failure'])

    def test_first_provider_error_takes_precedence_over_late_startup_failure(self):
        for stage, error_type, reason in (
            ('realtime_start', 'AppServerError', 'app_server_stream_closed'),
            ('webrtc_connect', 'TimeoutError', None),
        ):
            with self.subTest(stage=stage):
                startup = {'stage': stage, 'error_type': 'provider_error', 'category': 'permission'}
                result = {
                    'checkin_status': 'partial_or_failed', 'phone_transport': 'sdk', 'transcripts': [],
                    'failure_origin': {'stage': 'live_session_startup', 'error_type': error_type, 'reason': reason},
                    'app_server_failure': startup,
                }
                saved, runner = self.status(result)
                for receipt in (saved, runner):
                    self.assertEqual(receipt['status'], 'partial_or_failed')
                    self.assertEqual(receipt['failure'], 'provider_realtime_error')
                    self.assertEqual(receipt['failure_stage'], 'live_session_startup')
                    self.assertEqual(receipt['startup_failure'], startup)
                    self.assertEqual(receipt['request_id'], REQUEST['request_id'])
                    self.assertIsNone(receipt['call_id'])

    def test_older_failed_receipt_is_unchanged(self):
        old = {k: v for k, v in FAILED.items() if k not in ('failure_origin', 'app_server_failure', 'tunnel')}
        saved, runner = self.status(old)
        self.assertEqual(saved['failure'], 'TimeoutError')
        self.assertFalse({'failure_stage', 'startup_failure', 'tunnel', 'app_server_stderr'} & saved.keys())


if __name__ == '__main__':
    unittest.main()
