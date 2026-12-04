"""Bounded single-call launcher; import run() from the experiment coordinator.

No Twilio phone-number, webhook, trunk, SIP or deployed-worker configuration is
changed. Only this single Call resource is created and then ended.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import hmac
import secrets
import shutil
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from phone_bridge import PhoneBridge, health_proof, stream_twiml
from voicemail import AMD_TIMEOUT_SECONDS, VOICEMAIL_MAX_SECONDS, call_settings

# Public DNS/HTTPS readiness budget for a fresh quick tunnel, measured from the end of edge registration.
# The former 60 s was exhausted by 57 polls in one failed run; 120 s doubles the window while staying
# finite (registration has its own 45 s bound). Local resolution is only tried after a public
# resolver reports the name, or after DNS_ONLY_SECONDS, so an early local lookup cannot prime a
# negative cache; after that, a verified HTTPS answer is accepted even if every DoH answer is stale.
TUNNEL_READY_SECONDS = 120
DNS_ONLY_SECONDS = 10
HEALTH_ATTEMPT_SECONDS = 3
DOH_RESOLVERS = (('dns.google', 'https://dns.google/resolve'),
                 ('cloudflare', 'https://cloudflare-dns.com/dns-query'))
ENV_NAMES = {'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_FROM_NUMBER', 'TWILIO_API_KEY_SID', 'TWILIO_API_KEY_SECRET'}


def validate_target(target):
    if not isinstance(target, str) or not re.fullmatch(r'\+1[2-9]\d{9}', target):
        raise ValueError('An explicit authorized US E.164 target is required; there is no default destination')
    return target


def preflight(target=None, max_call_seconds=2700):
    """Validate injected settings without contacting any service or printing secrets."""
    validate_target(target)
    if not isinstance(max_call_seconds, int) or isinstance(max_call_seconds, bool) or max_call_seconds <= 0:
        raise ValueError('Call duration limit must be a positive integer')
    for name in ('TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_FROM_NUMBER'):
        if not os.environ.get(name): raise ValueError(f'{name} must be injected for the authorized phone experiment')
    if not re.fullmatch(r'AC[0-9a-fA-F]{32}', os.environ['TWILIO_ACCOUNT_SID']):
        raise ValueError('Invalid Twilio account SID format')
    if not re.fullmatch(r'\+1\d{10}', os.environ['TWILIO_FROM_NUMBER']):
        raise ValueError('Caller ID must be a US E.164 number')
    key, secret = os.environ.get('TWILIO_API_KEY_SID'), os.environ.get('TWILIO_API_KEY_SECRET')
    if bool(key) != bool(secret): raise ValueError('Inject both Twilio API key SID and secret')
    if key and not re.fullmatch(r'SK[0-9a-fA-F]{32}', key): raise ValueError('Invalid Twilio API key SID format')
    if not shutil.which('cloudflared'): raise ValueError('cloudflared is required')
    return {'destination_last4':target[-4:], 'maximum_call_seconds':max_call_seconds, 'single_call':True}


def call_parameters(public_base, nonce, from_number, *, target, max_call_seconds=2700, voicemail_enabled=False, ring_timeout_seconds=None):
    validate_target(target)
    if not re.fullmatch(r'https://[a-z0-9-]+\.trycloudflare\.com', public_base):
        raise ValueError('Only the ephemeral Cloudflare tunnel is permitted')
    if not re.fullmatch(r'[a-zA-Z0-9_-]{32,}', nonce): raise ValueError('Invalid ephemeral nonce')
    config = {'voicemail_enabled': voicemail_enabled}
    if ring_timeout_seconds is not None: config['ring_timeout_seconds'] = ring_timeout_seconds
    _, ringing = call_settings(config)
    params = {'To':target, 'From':from_number,
            'TimeLimit':str(max_call_seconds), 'Timeout':str(ringing), 'Record':'false',
            'StatusCallback':public_base+'/status/'+nonce, 'StatusCallbackEvent':'completed', 'StatusCallbackMethod':'POST'}
    if voicemail_enabled:
        params.update(Url=public_base+'/answer/'+nonce, Method='POST', MachineDetection='DetectMessageEnd',
                      AsyncAmd='false', MachineDetectionTimeout=str(AMD_TIMEOUT_SECONDS))
    else:
        params['Twiml'] = stream_twiml(public_base, nonce)
    return params


FIXED_REASON = re.compile(r'[a-z][a-z0-9_]{2,63}')


def failure_reason(exc):
    """A fixed, lowercase reason code from our own exceptions; never free text from a provider."""
    reason = getattr(exc, 'reason', None) or (str(exc) if isinstance(exc, RuntimeError) else '')
    return reason if FIXED_REASON.fullmatch(reason) else None


class TunnelSetupError(RuntimeError):
    """Fixed, redacted setup reason safe to retain in local evidence."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class CallbackTunnel:
    hostname: str
    port: int
    token_file: Path

    @property
    def public_url(self):
        return 'https://' + self.hostname


def callback_token_file(state_root):
    return Path(state_root).absolute() / 'callback-tunnel/token'


def load_callback_tunnel(state_root):
    """Read optional routing settings. Only cloudflared reads the token contents."""
    directory = Path(state_root) / 'callback-tunnel'
    config = directory / 'config.json'
    try:
        mode = config.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise TunnelSetupError('callback_tunnel_config_invalid') from None
    try:
        if not stat.S_ISREG(mode):
            raise ValueError
        data = json.loads(config.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or set(data) != {'hostname', 'port'}:
            raise ValueError
        host, port = data['hostname'], data['port']
        label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
        if (not isinstance(host, str) or len(host) > 253
                or not re.fullmatch(rf'(?:{label}\.)+(?=[a-z]){label}', host)
                or type(port) is not int or not 1 <= port <= 65535):
            raise ValueError
    except (OSError, ValueError):
        raise TunnelSetupError('callback_tunnel_config_invalid') from None
    token_file = callback_token_file(state_root)
    try:
        token = token_file.lstat()
        if (not stat.S_ISREG(token.st_mode) or stat.S_IMODE(token.st_mode) != 0o600
                or token.st_uid != os.geteuid() or token.st_size == 0):
            raise ValueError
    except (OSError, ValueError):
        raise TunnelSetupError('callback_tunnel_token_unusable') from None
    return CallbackTunnel(host, port, token_file)


def require_live_tunnel(process, diagnostics=None, reason='tunnel_exited_before_dial'):
    if process is not None and process.returncode is not None:
        if diagnostics is not None:
            diagnostics.update(phase='failed', failure_reason=reason)
        raise TunnelSetupError(reason)


def inspect_tunnel_log(data, diagnostics):
    """Retain categories only; raw logs contain ephemeral URLs and edge IPs."""
    lower = data.lower()
    if b'Registered tunnel connection' in data: diagnostics['connection_registered'] = True
    if b'ERR' in data: diagnostics['error_log_seen'] = True
    if b'origin certificate' in lower: diagnostics['origin_certificate_notice'] = True
    if b'unable to establish connection' in lower or b'failed to dial' in lower:
        diagnostics['edge_connection_failure'] = True
    if b'timeout' in lower or b'timed out' in lower: diagnostics['timeout_log_seen'] = True
    if b'tls' in lower and (b'failed' in lower or b'error' in lower): diagnostics['tls_error_seen'] = True
    if b'dial tcp [' in lower: diagnostics['ipv6_dial_failure'] = True


async def stop_tunnel(process, reader=None):
    """Stop the owned process with bounded waits, and always join its log reader."""
    try:
        if process is None:
            return
        # The process may exit between checking returncode and sending either signal.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            # Even after kill, a descendant holding the stderr pipe can delay wait().
            await asyncio.wait_for(process.wait(), 3)
    finally:
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


async def start_tunnel(port, diagnostics=None, registration_timeout=45, on_started=None, *,
                       callback=None, run_id=None):
    diagnostics = diagnostics if diagnostics is not None else {}
    started = time.monotonic()
    diagnostics['phase'] = 'starting'
    args = ['tunnel', '--config', '/dev/null']
    public_url = None
    if callback is None:
        args.extend(['--url', f'http://127.0.0.1:{port}'])
    args.extend(['--no-autoupdate', '--protocol', 'http2', '--loglevel', 'info'])
    if callback is not None:
        if callback.port != port:
            raise TunnelSetupError('callback_tunnel_port_mismatch')
        if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{32}', run_id):
            raise TunnelSetupError('callback_tunnel_run_id_invalid')
        args.extend(['--tag', 'callback-run=' + run_id, 'run', '--token-file', str(callback.token_file)])
        public_url = callback.public_url
        diagnostics.update(mode='named', assigned_hostname=callback.hostname, hostname_assigned=True)
    process = await asyncio.create_subprocess_exec(
        shutil.which('cloudflared'), *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        env={k:v for k,v in os.environ.items() if k in {'PATH','HOME','TMPDIR','LANG','LC_ALL','SSL_CERT_FILE','SSL_CERT_DIR'}})
    ready = asyncio.Event()
    async def read_logs():
        nonlocal public_url
        while line := await process.stderr.readline():
            inspect_tunnel_log(line, diagnostics)
            match = re.search(rb'https://[a-z0-9-]+\.trycloudflare\.com', line) if public_url is None else None
            if match:
                candidate = match.group().decode()
                label = urlsplit(candidate).hostname.split('.')[0]
                # The current cloudflared emits the assigned URL inside its box banner.
                # Ignore API/placeholder URLs and all error-line URLs.
                if b'|' not in line or b'ERR' in line or label in {'api','www','example','test','your-tunnel'}:
                    diagnostics['non_banner_or_reserved_url_ignored'] = True
                    continue
                public_url = candidate
                diagnostics.update(assigned_hostname=urlsplit(candidate).hostname, hostname_assigned=True, url_from_creation_banner=True, reserved_hostname_selected=False)
            if public_url and diagnostics.get('connection_registered'):
                if not ready.is_set():
                    diagnostics.update(phase='edge_registered', registered_elapsed_seconds=round(time.monotonic()-started,3))
                    ready.set()
        if not ready.is_set():
            diagnostics['process_exited_before_registration'] = True
            ready.set()  # Wake startup so it can fail immediately on EOF.
    task = None
    try:
        if on_started is not None:
            on_started(process)
        task = asyncio.create_task(read_logs())
        try:
            await asyncio.wait_for(ready.wait(), registration_timeout)
        except TimeoutError:
            raise TunnelSetupError('tunnel_registration_timeout') from None
        if diagnostics.get('process_exited_before_registration'):
            raise TunnelSetupError('tunnel_exited_before_registration')
        return process, task, public_url
    except BaseException as exc:
        diagnostics.update(phase='failed', failure_reason=getattr(exc, 'reason', 'tunnel_start_failed'))
        try:
            await stop_tunnel(process, task)
        except Exception as cleanup_exc:
            diagnostics['tunnel_cleanup_error_type'] = type(cleanup_exc).__name__
        raise


async def _public_dns(http, host, diagnostics, budget):
    """One round over public DoH resolvers: True when any lists the assigned name. Readiness hint only."""
    attempt = min(HEALTH_ATTEMPT_SECONDS, budget)
    async def ask(name, url):
        try:
            async with http.get(url, params={'name': host, 'type': 'A'}, headers={'Accept': 'application/dns-json'},
                                timeout=aiohttp.ClientTimeout(total=attempt)) as response:
                data = await response.json(content_type=None)
                if not isinstance(data, dict): raise ValueError('Unexpected DNS JSON shape')
                status = data.get('Status')
                if response.status == 200 and status == 0 and any(
                        isinstance(answer, dict) and answer.get('type') in {1, 28} for answer in data.get('Answer', [])):
                    return name, 'published'
                return name, 'NXDOMAIN' if status == 3 else 'HTTP%d' % response.status if response.status != 200 else 'not_published'
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as exc:
            return name, type(exc).__name__
    results = dict(await asyncio.gather(*(ask(name, url) for name, url in DOH_RESOLVERS)))
    diagnostics['public_dns_attempts'] = diagnostics.get('public_dns_attempts', 0) + 1
    diagnostics['public_dns_last'] = results
    return 'published' in results.values()


async def _probe_health(http, public_url, nonce, budget):
    """(verdict, detail). Ordinary OS resolution, verified TLS, no redirects, bounded body, nonce proof."""
    try:
        async with http.get(public_url+'/health/'+nonce, allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=min(HEALTH_ATTEMPT_SECONDS, budget))) as response:
            if response.status != 200:
                return ('redirect' if 300 <= response.status < 400 else 'http_status'), 'HTTP%d' % response.status
            body = b''
            async for chunk in response.content.iter_chunked(64):
                body += chunk
                if len(body) > 64: break
            proof = response.headers.get('X-Call-Health', '')
            if body != b'ready' or not proof.isascii() or not hmac.compare_digest(proof, health_proof(nonce)):
                return 'invalid_response', 'HTTP200_unexpected_answer'
            return 'ready', None
    except aiohttp.ClientConnectorCertificateError: return 'tls', 'ClientConnectorCertificateError'
    except aiohttp.ClientSSLError: return 'tls', 'ClientSSLError'
    except aiohttp.ClientConnectorError as exc:
        # Distinguish name resolution from a reachable name whose connection fails.
        dns = isinstance(exc, getattr(aiohttp, 'ClientConnectorDNSError', ())) or isinstance(exc.os_error, socket.gaierror)
        return ('dns' if dns else 'connect'), type(exc).__name__
    except TimeoutError: return 'timeout', 'TimeoutError'
    except aiohttp.ClientError as exc: return 'client_error', type(exc).__name__


async def wait_for_tunnel_health(http, public_url, nonce, timeout=TUNNEL_READY_SECONDS, diagnostics=None,
                                 process=None, clock=time.monotonic, sleep=asyncio.sleep):
    """Wait until the callback host serves this process's health answer over verified HTTPS.

    Public DoH only says when to start; it never vetoes a verified HTTPS answer. Success needs a 200,
    exact body and nonce proof from the assigned host with no redirect. Nothing overrides DNS or TLS.
    `timeout` is the TOTAL budget: every request is capped by what remains, no probe starts after it
    ends, and an answer that arrives after it is not accepted.
    """
    diagnostics = diagnostics if diagnostics is not None else {}
    host = urlsplit(public_url).hostname
    diagnostics.update(phase='dns_publication', assigned_hostname=host, health_budget_seconds=timeout)
    started = clock()
    deadline = started + timeout
    published = False
    attempts = 0
    verdicts = set()
    while clock() < deadline:
        require_live_tunnel(process, diagnostics, 'tunnel_exited_before_health')
        if not published:
            published = await _public_dns(http, host, diagnostics, deadline-clock())
            if published:
                diagnostics.update(public_dns_published=True, public_dns_wait_seconds=round(clock()-started, 3), phase='public_health')
            if clock() >= deadline: break  # budget ended during the lookup: no probe
        if published or clock() - started >= DNS_ONLY_SECONDS:
            attempts += 1
            verdict, detail = await _probe_health(http, public_url, nonce, deadline-clock())
            if clock() >= deadline and verdict == 'ready':
                verdict, detail = 'timeout', 'TimeoutError'  # arrived after the budget: not accepted
            verdicts.add(verdict)
            diagnostics.update(health_attempts=attempts, last_health_verdict=verdict, last_health_error_type=detail)
            if verdict == 'ready':
                require_live_tunnel(process, diagnostics, 'tunnel_exited_before_health')
                diagnostics.update(phase='public_ready', public_ready_seconds=round(clock()-started, 3),
                                   ready_via='dns_then_https' if published else 'https_despite_public_dns')
                return 200
            diagnostics['phase'] = 'public_health'
            delay = min(1.5 ** (attempts-1), 4)
        else:
            delay = 1
        await sleep(min(delay, max(0, deadline-clock())))
    if verdicts & {'redirect', 'invalid_response'}: reason = 'public_health_rejected'
    elif verdicts - {'dns'}: reason = 'public_health_timeout'
    elif verdicts: reason = 'local_dns_resolution_timeout' if published else 'dns_publication_timeout'
    else: reason = 'public_health_timeout' if published else 'dns_publication_timeout'  # budget ended before any probe
    diagnostics.update(phase='failed', failure_reason=reason, public_dns_published=published)
    raise TunnelSetupError(reason)


async def prepare_dial(http, public_url, nonce, before_dial=None, diagnostics=None, process=None):
    """Gate paid session startup and dialing on a successful public health check."""
    await wait_for_tunnel_health(http, public_url, nonce, diagnostics=diagnostics, process=process)
    if before_dial is not None:
        await before_dial()


async def hangup_and_reconcile(http, call_url, auth, summary):
    """A failed status lookup must never prevent this call's hangup attempt."""
    state = None
    try:
        async with http.get(call_url, auth=auth) as response:
            summary['pre_hangup_http_status'] = response.status
            state = (await response.json(content_type=None)).get('status')
    except Exception as exc:
        summary['pre_hangup_error_type'] = type(exc).__name__
    hangup_status = 'canceled' if state in {'queued', 'ringing', 'initiated'} else 'completed'
    try:
        async with http.post(call_url, auth=auth, data={'Status':hangup_status}) as response:
            summary['hangup_http_status'] = response.status
    except Exception as exc:
        summary['hangup_error_type'] = type(exc).__name__
    try:
        async with http.get(call_url, auth=auth) as response:
            summary['billing_http_status'] = response.status
            data = await response.json(content_type=None)
            summary['twilio_status'] = data.get('status')
            summary['duration_seconds'] = data.get('duration')
            summary['twilio_call_price'] = data.get('price')
            summary['twilio_price_unit'] = data.get('price_unit')
            summary['billing'] = 'connectivity_price_only_media_stream_usage_separate'
    except Exception as exc:
        summary['billing_error_type'] = type(exc).__name__


async def run(*, room_url, room_token, agent_identity='agent', output_dir, target, on_connected=None, session=None, stop_event=None, before_dial=None, max_call_seconds=2700, voicemail_enabled=False, on_voicemail=None, ring_timeout_seconds=None):
    """Place exactly one authorized call after all local and tunnel setup succeeds.

    This function is an execution surface. Its caller must enforce user
    authorization and the one-attempt slot. The configured carrier and local limits apply.
    """
    preflight(target, max_call_seconds)
    settings = {'voicemail_enabled': voicemail_enabled}
    if ring_timeout_seconds is not None: settings['ring_timeout_seconds'] = ring_timeout_seconds
    _, ringing = call_settings(settings)
    output = Path(output_dir)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    account = os.environ['TWILIO_ACCOUNT_SID']
    auth_token = os.environ['TWILIO_AUTH_TOKEN']
    auth = aiohttp.BasicAuth(os.environ.get('TWILIO_API_KEY_SID') or account,
                             os.environ.get('TWILIO_API_KEY_SECRET') or auth_token)
    base = f'https://api.twilio.com/2010-04-01/Accounts/{account}/Calls'
    bridge = PhoneBridge(auth_token=auth_token, account_sid=account, nonce=secrets.token_urlsafe(32),
                         output_dir=output, agent_identity=agent_identity, on_connected=on_connected,
                         voicemail_enabled=voicemail_enabled, on_voicemail=on_voicemail)
    tunnel = drain = None
    created = False
    summary = {'status':'not_created', 'call_limit_seconds':max_call_seconds, 'ring_timeout_seconds':ringing,
               'voicemail_enabled':voicemail_enabled, 'voicemail_limit_seconds':VOICEMAIL_MAX_SECONDS,
               'destination_last4':target[-4:], 'billing':'pending', 'tunnel_diagnostics':{}}
    started = time.monotonic()
    handler = None
    try:
        port = await bridge.prepare(room_url, room_token)
        tunnel, drain, public_url = await start_tunnel(port, diagnostics=summary['tunnel_diagnostics'])
        bridge.public_base = public_url
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, raise_for_status=False) as http:
            await prepare_dial(http, public_url, bridge.nonce, before_dial, diagnostics=summary['tunnel_diagnostics'], process=tunnel)
            if session:
                def user_state(event):
                    if event.new_state == 'speaking': bridge.task(bridge.clear())
                handler = user_state
                session.on('user_state_changed', handler)
            bridge.log('single_call_create_attempt')
            summary['status'] = 'create_attempted'
            # No retries: an ambiguous timeout must never initiate a second call.
            async with http.post(base+'.json', auth=auth, data=call_parameters(public_url, bridge.nonce, os.environ['TWILIO_FROM_NUMBER'], target=target, max_call_seconds=max_call_seconds, voicemail_enabled=voicemail_enabled, ring_timeout_seconds=ringing)) as response:
                payload = await response.json(content_type=None)
                if response.status != 201:
                    summary['twilio_error_code'] = payload.get('code')
                    raise RuntimeError('Twilio single-call creation rejected')
                sid = payload.get('sid', '')
                if not re.fullmatch(r'CA[0-9a-fA-F]{32}', sid): raise RuntimeError('Invalid returned CallSid')
                bridge.set_call_sid(sid)
                created = True
                summary.update(status='created', call_sid=sid)
            # Allow configured ringing, Twilio's possible 5-second buffer and AMD.
            waits = [asyncio.create_task(bridge.ended.wait()), asyncio.create_task(tunnel.wait())]
            stop_waiter = asyncio.create_task(stop_event.wait()) if stop_event is not None else None
            if stop_waiter is not None: waits.append(stop_waiter)
            voicemail_watchdog = asyncio.create_task(bridge.voicemail_watchdog()) if voicemail_enabled else None
            try:
                done, pending = await asyncio.wait(waits, timeout=max_call_seconds+ringing+5+(AMD_TIMEOUT_SECONDS if voicemail_enabled else 0), return_when=asyncio.FIRST_COMPLETED)
                if not done: bridge.log('phone_watchdog_expired')
                elif stop_waiter is not None and stop_waiter in done and stop_event.is_set():
                    if not bridge.voicemail_started.is_set():
                        await bridge.drain_playout()
                    bridge.log('coordinator_stop_received')
                elif waits[1] in done: bridge.log('temporary_tunnel_exited')
            finally:
                if voicemail_watchdog is not None: waits.append(voicemail_watchdog)
                for waiter in waits: waiter.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
            summary['status'] = 'ended' if bridge.started.is_set() else 'no_media_stream'
            if bridge.voicemail_started.is_set():
                summary['status'] = 'voicemail_played' if bridge.voicemail_played else 'voicemail_attempted'
            if bridge.failure:
                summary.update(status='failed', bridge_error_type=bridge.failure)
    except BaseException as exc:
        summary['error_type'] = type(exc).__name__
        if isinstance(exc, TunnelSetupError): summary['setup_failure_reason'] = exc.reason
        if isinstance(exc, asyncio.CancelledError): summary['status'] = 'canceled'
        else: summary['status'] = 'failed'
        raise
    finally:
        if handler and session:
            with contextlib.suppress(Exception): session.off('user_state_changed', handler)
        # Cancellation, provider failure, stream disconnect and success all end THIS call.
        if created:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as http:
                    await hangup_and_reconcile(http, base+'/'+bridge.call_sid+'.json', auth, summary)
            except Exception as exc:
                summary['hangup_or_billing_error_type'] = type(exc).__name__
        try: await bridge.close()
        except Exception as exc: summary['bridge_cleanup_error_type'] = type(exc).__name__
        summary['answered_by'] = bridge.answered_by
        summary['delivery'] = bridge.delivery()
        if summary['status'] == 'voicemail_played' and not summary['delivery'].get('playback_completed'):
            summary['status'] = 'voicemail_attempted'
        tunnel_cleanup_error = None
        try:
            await stop_tunnel(tunnel, drain)
        except Exception as exc:
            summary['tunnel_cleanup_error_type'] = type(exc).__name__
            if 'error_type' not in summary:
                tunnel_cleanup_error = exc
                summary['status'] = 'failed'
        summary['elapsed_seconds'] = round(time.monotonic()-started, 3)
        path = output/'phone-summary.json'
        path.write_text(json.dumps(summary, indent=2)+'\n'); path.chmod(0o600)
        if tunnel_cleanup_error is not None:
            raise tunnel_cleanup_error
    return summary
