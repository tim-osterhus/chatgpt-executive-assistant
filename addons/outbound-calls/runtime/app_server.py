"""Sandboxed Codex App Server V3 WebRTC media probe. No telephone client."""
from __future__ import annotations

import asyncio
import audioop
import contextlib
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import shutil
import time
import wave
import uuid

from call_profiles import select_profile

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from av import AudioFrame, AudioResampler

ROOT = Path(__file__).resolve().parent
STATE = ROOT.parent / ".state"
FRAME_SAMPLES = 960
RATE = 48000
SILENCE = bytes(FRAME_SAMPLES * 2)
# Request bounds. Cold app-server startup was observed near 9 seconds, past the ordinary 7-second
# limit, so initialize alone gets a longer finite deadline (about 2x the observation). Every other
# request keeps the ordinary bound; the realtime start keeps its existing longer one.
INITIALIZE_TIMEOUT_SECONDS = 20
RPC_TIMEOUT_SECONDS = 7
REALTIME_START_TIMEOUT_SECONDS = 22
# Bounded diagnostic copy of the app-server's stderr: last lines only, each cut before persisting.
STDERR_TAIL_LINES = 12
STDERR_LINE_CHARS = 240
STDERR_SCAN_BYTES = 2000  # head of one line that is inspected; the rest is drained and discarded
_REDACTIONS = (
    # A sensitive header key may be bare, quoted (JSON, Python dict, bytes) or escaped-quoted at any depth. The whole
    # rest of the line is dropped so no value, short or long, survives; this runs before every other rule.
    (re.compile(r"(?i)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key)\b(?:\\*[\"']\s*[:=,]|\s*[:=]).*"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[\w-]{4,}(?:\.[\w-]*){1,2}"), "[JWT]"),
    # Any other sensitive key, at any escaping depth, also loses the rest of its line: a value may itself be quoted,
    # escaped or nested, so its end is not parsed. Over-redacting an ordinary line is the accepted cost.
    (re.compile(r"""(?i)((?:\\*["'])?\b[\w-]*(?:token|secret|password|passwd|api[_-]?key|credential|verifier)[\w-]*"""
                r"""(?:\\*["']\s*[:=,]|\s*[:=])\s*).*"""), r"\1[REDACTED]"),
    (re.compile(r"(?i)(https?://[^\s?#\"']+)[?#]\S*"), r"\1?[REDACTED]"),
    # Long opaque runs go first: it also keeps the later patterns linear on pathological lines.
    (re.compile(r"[A-Za-z0-9_+=-]{32,}"), "[REDACTED]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"/(Users|home)/[^/\s]+"), r"/\1/<user>"),
)


def redact_log_text(text):
    """Remove credentials and personal identifiers from one diagnostic line."""
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class AppServerError(RuntimeError):
    pass


def environment():
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(STATE / "home"), "CODEX_HOME": str(STATE / "profile"),
        "TMPDIR": str(STATE / "tmp"), "XDG_CACHE_HOME": str(STATE / "cache"),
        "LANG": "en_US.UTF-8", "NO_COLOR": "1",
    }


def pcm_fixture(path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
            raise AppServerError("fixture_requires_48k_mono_pcm16")
        pcm = wav.readframes(wav.getnframes())
    return [pcm[i:i + len(SILENCE)].ljust(len(SILENCE), b"\0")
            for i in range(0, len(pcm), len(SILENCE))]


class InputTrack(AudioStreamTrack):
    """A paced 48k mono track with silence when no external media is queued."""

    def __init__(self):
        super().__init__()
        self.queue = asyncio.Queue(maxsize=15)
        self.fixture = iter(())
        self.frames_with_signal = 0

    async def recv(self):
        clock_frame = await super().recv()
        pcm = next(self.fixture, None)
        if pcm is None:
            pcm = self.queue.get_nowait() if not self.queue.empty() else SILENCE
        if audioop.rms(pcm, 2) > 100:
            self.frames_with_signal += 1
        frame = AudioFrame(format="s16", layout="mono", samples=FRAME_SAMPLES)
        frame.planes[0].update(pcm)
        frame.sample_rate = RATE
        frame.pts = clock_frame.pts * 6
        frame.time_base = Fraction(1, RATE)
        return frame


class MediaPeer:
    def __init__(self, emit_pcm):
        self.connection = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.input = InputTrack()
        self.connection.addTrack(self.input)
        self.channel = self.connection.createDataChannel("oai-events")
        self.connected = asyncio.Event()
        self.received_signal = asyncio.Event()
        self.frames_with_signal = 0
        self.frames_received = 0
        self.reader = None
        self.emit_pcm = emit_pcm

        @self.connection.on("connectionstatechange")
        def state_changed():
            if self.connection.connectionState == "connected":
                self.connected.set()

        @self.connection.on("track")
        def track_received(track):
            if track.kind == "audio" and self.reader is None:
                self.reader = asyncio.create_task(self.receive_audio(track))

    async def offer(self):
        await self.connection.setLocalDescription(await self.connection.createOffer())
        return self.connection.localDescription.sdp

    async def answer(self, sdp):
        await self.connection.setRemoteDescription(RTCSessionDescription(sdp, "answer"))
        await asyncio.wait_for(self.connected.wait(), 15)

    async def receive_audio(self, track):
        convert = AudioResampler(format="s16", layout="mono", rate=RATE, frame_size=FRAME_SAMPLES)
        while True:
            for frame in convert.resample(await track.recv()):
                pcm = bytes(frame.planes[0])[:len(SILENCE)]
                self.frames_received += 1
                if audioop.rms(pcm, 2) > 100:
                    self.frames_with_signal += 1
                    if self.frames_with_signal >= 10:
                        self.received_signal.set()
                await self.emit_pcm(pcm)

    async def close(self):
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.input.stop()
        await self.connection.close()


def error_category(message):
    value = message.lower()
    for words, category in (
        (("401", "unauthorized", "not logged", "authentication"), "authentication"),
        (("403", "forbidden", "permission", "entitlement"), "permission"),
        (("404", "not found"), "route_or_model_not_found"),
        (("429", "rate limit", "quota"), "rate_limit"),
        (("sdp", "webrtc", "ice", "dtls"), "webrtc_negotiation"),
        (("unsupported", "not supported", "invalid"), "unsupported_or_invalid"),
    ):
        if any(word in value for word in words):
            return category
    return "unclassified"


class AppServer:
    def __init__(self, result, backend_profile=None):
        self.result = result
        self.backend_profile = backend_profile or select_profile()
        self.thread_id = None
        self.session_id = str(uuid.uuid4())
        self.pending = {}
        self.realtime_start_waiter = None
        self.sequence = 0
        self.started = asyncio.Event()
        self.sdp_ready = asyncio.Event()
        self.closed = asyncio.Event()
        self.transcribed = asyncio.Event()
        self.failed = asyncio.Event()
        self.sdp = None
        self.transcripts = []
        self.process = None
        self.reader = None
        self.start_requested = False
        self.stage = "created"
        self.closing = False  # set only by our own close(); EOF afterwards is intentional
        self.stderr_task = None
        self.stderr = {"bytes": 0, "lines": 0, "tail": []}

    def note_failure(self, **fields):
        """Keep the first explicit cause; later cleanup noise must not replace it."""
        if self.closing:
            return
        self.result.setdefault("app_server_failure", {"stage": self.stage, **fields})

    async def drain_stderr(self):
        """Always read to EOF so the child never blocks on a full pipe; keep only a redacted tail."""
        buffer, cut = bytearray(), False

        def finish():
            nonlocal buffer, cut
            self.stderr["lines"] += 1
            line = redact_log_text(buffer.decode("utf-8", "replace")).strip()
            if line:
                self.stderr["tail"].append(line[:STDERR_LINE_CHARS] + ("..." if cut or len(line) > STDERR_LINE_CHARS else ""))
                del self.stderr["tail"][:-STDERR_TAIL_LINES]
            buffer, cut = bytearray(), False

        while chunk := await self.process.stderr.read(4096):
            self.stderr["bytes"] += len(chunk)
            parts = chunk.split(b"\n")
            for index, part in enumerate(parts):
                room = STDERR_SCAN_BYTES - len(buffer)
                cut = cut or len(part) > room
                buffer += part[:max(room, 0)]
                if index < len(parts) - 1:
                    finish()
        if buffer:
            finish()

    async def open(self, cwd):
        self.stage = "spawn"
        self.process = await asyncio.create_subprocess_exec(
            shutil.which("codex"), "app-server", "--listen", "stdio://", "--enable", "realtime_conversation",
            "-c", 'forced_login_method="chatgpt"', "-c", 'cli_auth_credentials_store="file"',
            "-c", "check_for_update_on_startup=false", "-c", "analytics.enabled=false",
            "-c", "feedback.enabled=false", "-c", "features.apps=false", "-c", "features.plugins=false",
            "-c", "features.shell_tool=false", "-c", "features.browser_use=false",
            "-c", "features.computer_use=false", "-c", "features.multi_agent=false",
            "-c", 'web_search="disabled"', cwd=cwd, env=environment(), limit=1_048_576,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self.reader = asyncio.create_task(self.read())
        self.stderr_task = asyncio.create_task(self.drain_stderr())
        self.result["app_server_stderr"] = self.stderr
        self.stage = "initialize"
        await self.request("initialize", {
            "clientInfo": {"name": "isolated-codex-voice-test", "version": "0.1"},
            "capabilities": {"experimentalApi": True},
        })
        await self.send({"method": "initialized"})
        self.stage = "account_read"
        account = (await self.request("account/read", {"refreshToken": False})).get("account")
        self.result["account_type"] = account["type"] if account else None
        if self.result["account_type"] != "chatgpt":
            raise AppServerError("isolated_chatgpt_login_required")
        self.stage = "list_voices"
        voices = (await self.request("thread/realtime/listVoices", {}))["voices"]
        self.result["sol_listed"] = "sol" in voices["v2"] or "sol" in voices["v1"]
        profile = self.backend_profile
        self.stage = "thread_start"
        started = await self.request("thread/start", {
            "cwd": str(cwd), "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
            "model": profile["model"], "serviceTier": profile["service_tier"],
            "allowProviderModelFallback": False,
            "config": {
                "model_reasoning_effort": profile["effort"], "features.fast_mode": True,
                "features.shell_tool": False, "features.apps": False, "features.plugins": False,
                "features.browser_use": False, "features.computer_use": False,
                "features.multi_agent": False, "web_search": "disabled",
            },
            "developerInstructions": "User-authorized assistant phone call. No tools, delegation, or other side effects.",
        })
        tier = started.get("serviceTier")
        expected_tiers = {"fast", "priority"} if profile["service_tier"] == "fast" else {"default"}
        if (started.get("model") != profile["model"]
                or started.get("reasoningEffort") != profile["effort"] or tier not in expected_tiers):
            raise AppServerError("unexpected_backend_profile")
        self.thread_id = started["thread"]["id"]
        self.result["backend_profile"] = {
            "outcome": profile["outcome"], "model": started["model"],
            "effort": started["reasoningEffort"], "service_tier": tier,
        }
        self.result.update(thread_id=self.thread_id, requested_realtime_session_id=self.session_id)
        self.stage = "app_server_ready"

    async def send(self, message):
        self.process.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.sequence += 1
        id_ = self.sequence
        realtime_start = method == "thread/realtime/start"
        limit = (INITIALIZE_TIMEOUT_SECONDS if method == "initialize"
                 else REALTIME_START_TIMEOUT_SECONDS if realtime_start else RPC_TIMEOUT_SECONDS)
        waiter = self.pending[id_] = asyncio.get_running_loop().create_future()
        if realtime_start:
            self.realtime_start_waiter = waiter
        began = time.monotonic()
        async def exchange():
            await self.send({"id": id_, "method": method, "params": params})
            return await waiter
        try:
            # The limit covers the write, its drain and the reply, so a blocked pipe cannot outlast it.
            response = await asyncio.wait_for(exchange(), limit)
        except TimeoutError as exc:
            if realtime_start and self.result.get("app_server_failure", {}).get("error_type") == "provider_error":
                raise AppServerError("provider_realtime_error") from None
            # The caller sees a classified error; the original timing facts are kept in the result.
            self.note_failure(error_type="TimeoutError", rpc=method, timeout_seconds=limit,
                              elapsed_seconds=round(time.monotonic() - began, 3))
            raise AppServerError("app_server_initialize_timeout" if method == "initialize" else "app_server_rpc_timeout") from exc
        except (BrokenPipeError, ConnectionResetError) as exc:
            self.note_failure(error_type=type(exc).__name__, rpc=method, elapsed_seconds=round(time.monotonic() - began, 3))
            raise AppServerError("app_server_stream_closed") from exc
        finally:
            self.pending.pop(id_, None)
            if realtime_start:
                self.realtime_start_waiter = None
                if waiter.done() and not waiter.cancelled():
                    waiter.exception()  # A blocked pipe drain may not have reached the waiter.
        self.result.setdefault("rpc_elapsed_seconds", {}).setdefault(method, round(time.monotonic() - began, 3))
        if "error" in response:
            err = response["error"]
            self.result["rpc_error"] = {
                "method": method, "code": err.get("code"),
                "category": error_category(err.get("message", "")),
            }
            self.note_failure(error_type="rpc_rejected", rpc=method, code=err.get("code"))
            raise AppServerError("app_server_rpc_rejected")
        return response["result"]

    async def read(self):
        try:
            while line := await self.process.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.result.setdefault("provider_error_category", "app_server_protocol_error")
                    self.note_failure(error_type="invalid_stdout_message")
                    return
                if "id" in msg:
                    if "method" in msg:
                        await self.send({"id": msg["id"], "error": {"code": -32601, "message": "Unavailable in isolated voice test"}})
                    elif (waiter := self.pending.get(msg["id"])) is not None and not waiter.done():
                        waiter.set_result(msg)
                    continue
                p = msg.get("params") or {}
                if not self.thread_id or p.get("threadId") != self.thread_id:
                    continue
                method = msg.get("method")
                if method == "thread/realtime/started":
                    self.result["observed_realtime_session_id"] = p.get("realtimeSessionId")
                    self.result["version"] = p.get("version")
                    self.started.set()
                elif method == "thread/realtime/sdp":
                    self.sdp = p["sdp"]
                    self.sdp_ready.set()
                elif method == "thread/realtime/transcript/done":
                    self.transcripts.append({"role": p["role"], "text": p["text"]})
                    self.transcribed.set()
                elif method == "thread/realtime/closed":
                    self.closed.set()
                elif method == "thread/realtime/error":
                    if not self.closing:
                        category = error_category(p.get("message", ""))
                        self.result.setdefault("provider_error_category", category)
                        waiter = self.realtime_start_waiter
                        if waiter is None:
                            self.note_failure(error_type="provider_error", category=category)
                        else:
                            self.note_failure(error_type="provider_error", category=category, rpc="thread/realtime/start")
                            if not waiter.done():
                                waiter.set_exception(AppServerError("provider_realtime_error"))
                    self.failed.set()
                elif method == "turn/started":
                    self.result["backend_turns_started"] = self.result.get("backend_turns_started", 0) + 1
                elif method == "turn/completed":
                    status = p.get("turn", {}).get("status")
                    if status == "completed":
                        self.result["backend_turns_completed"] = self.result.get("backend_turns_completed", 0) + 1
                    elif status == "failed":
                        self.result["provider_error_category"] = "backend_turn_failed"
                        self.failed.set()
        finally:
            if not self.closed.is_set():
                if not self.closing:  # an EOF we did not cause is a genuine app-server failure
                    self.result.setdefault("provider_error_category", "app_server_stream_closed")
                    self.note_failure(error_type="stream_closed")
                self.failed.set()
            for waiter in self.pending.values():
                if not waiter.done():
                    waiter.set_exception(AppServerError("app_server_stream_closed"))

    async def until(self, condition, timeout):
        waits = [asyncio.create_task(event.wait()) for event in (condition, self.failed)]
        try:
            ready, _ = await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if self.failed.is_set():
                self.note_failure(error_type="provider_error")
                raise AppServerError("provider_realtime_error")
            if not ready:
                self.note_failure(error_type="TimeoutError", timeout_seconds=timeout)
                raise AppServerError("provider_event_timeout")
        finally:
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def start(self, peer, prompt):
        self.stage = "realtime_start"
        offer = await peer.offer()
        self.result["offer_created"] = True
        self.start_requested = True
        await self.request("thread/realtime/start", {
            "threadId": self.thread_id, "outputModality": "audio", "voice": "sol",
            "transport": {"type": "webrtc", "sdp": offer}, "version": "v3",
            "model": "gpt-live-1-codex", "includeStartupContext": False,
            "realtimeSessionId": self.session_id, "clientManagedHandoffs": False,
            "codexResponsesAsItems": False, "codexResponseHandoffMode": "thinking", "prompt": prompt,
        })
        self.result["realtime_start_acknowledged"] = True
        self.stage = "realtime_started"
        await self.until(self.started, 15)
        if self.result["version"] != "v3":
            raise AppServerError("unexpected_provider_version")
        observed = self.result["observed_realtime_session_id"]
        if observed and observed != self.session_id:
            raise AppServerError("unexpected_realtime_session_id")
        self.stage = "provider_sdp"
        await self.until(self.sdp_ready, 15)
        self.result["provider_answer_received"] = True
        self.stage = "webrtc_connect"
        await peer.answer(self.sdp)
        self.result["webrtc_connected"] = True
        self.stage = "live"

    async def close(self):
        if self.process is None:
            return
        self.closing = True  # EOF from here on is our own shutdown, not an app-server failure
        self.stage = "close"
        try:
            if self.start_requested and self.process.returncode is None and not self.closed.is_set():
                with contextlib.suppress(AppServerError, OSError, TimeoutError):
                    await self.request("thread/realtime/stop", {"threadId": self.thread_id})
                    self.result["stop_acknowledged"] = True
                    await asyncio.wait_for(self.closed.wait(), 3)
            self.result["closed_notification"] = self.closed.is_set()
            if self.process.returncode is None:
                self.process.stdin.close()
                if not await self.exited(4):
                    with contextlib.suppress(ProcessLookupError):
                        self.process.terminate()
                    await self.exited(3)
        finally:
            # Also reached on cancellation: never leave the child or helper tasks behind. Every wait here is bounded.
            if self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
                if not await self.exited(3):
                    self.cleanup_error("app_server_exit_unconfirmed")
            self.result["app_server_exit_code"] = self.process.returncode
            tasks = [task for task in (self.reader, self.stderr_task) if task is not None]
            if tasks:
                # Both streams end at process exit unless a descendant still holds an inherited pipe open.
                _, held = await asyncio.wait(tasks, timeout=2)
                if held:
                    self.cleanup_error("app_server_streams_held_open")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            # Release our pipe ends (a holder then sees EPIPE). asyncio exposes no public close on Process.
            transport = getattr(self.process, "_transport", None)
            if transport is not None:
                transport.close()

    async def exited(self, seconds):
        """Poll the reaped exit status. Process.wait() also waits for every pipe to close, which a descendant
        holding inherited stdout/stderr can postpone indefinitely, even after the child itself was killed."""
        deadline = time.monotonic() + seconds
        while self.process.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return self.process.returncode is not None

    def cleanup_error(self, kind):
        """Cleanup problems are recorded beside, never in place of, the first failure."""
        entry = {"stage": "app_server", "type": kind}  # same shape as the runner's cleanup entries
        errors = self.result.setdefault("cleanup_errors", [])
        if entry not in errors:
            errors.append(entry)
