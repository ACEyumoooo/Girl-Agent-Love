"""Bounded live PCM transport; no engine or story state lives here."""
import base64
from collections import deque
from concurrent.futures import Future
import io
import json
from queue import Queue
import threading
import time
import wave

sessions = {}


class DaemonPool:
    def __init__(self, workers):
        self.queue = Queue()
        for index in range(workers):
            threading.Thread(target=self.run, name="gal-voice-%d" % index, daemon=True).start()

    def submit(self, function, *args):
        future = Future()
        self.queue.put((future, function, args))
        return future

    def run(self):
        while True:
            future, function, args = self.queue.get()
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(function(*args))
                except Exception as exc:
                    future.set_exception(exc)
            self.queue.task_done()


foreground = DaemonPool(1)
executor = DaemonPool(3)


class Cancelled(Exception):
    pass


def wav_bytes(pcm, audio_format):
    rate, channels, width = audio_format
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)
    return output.getvalue()


class Session:
    def __init__(self, job, turn):
        self.job = job
        self.turn = turn
        self.enqueued = time.monotonic()
        self.condition = threading.Condition()
        self.chunks = deque()
        self.pcm = bytearray()
        self.cursor = 0
        self.buffered = 0
        self.audio_format = None
        self.cancelled = False
        self.done = False
        self.failed = False
        self.live = True
        self.claimed = False
        self.submitted = False
        self.playing = False
        self.end_at = 0.0
        self.first = None
        self.visible = None
        self.future = None
        self.work = None
        self.underruns = 0

    def cancel(self):
        with self.condition:
            self.cancelled = True
            self.chunks.clear()
            self.buffered = 0
            self.condition.notify_all()

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def feed(self, pcm, audio_format):
        self.check()
        if self.audio_format is not None and self.audio_format != audio_format:
            raise ValueError("Audio format changed during stream")
        self.audio_format = audio_format
        rate, channels, width = audio_format
        frame = channels * width
        if len(pcm) % frame:
            raise ValueError("Incomplete PCM frame")
        if not pcm:
            return
        if self.first is None:
            self.first = time.monotonic()
        with self.condition:
            if len(self.pcm) + len(pcm) > 50 * 1024 * 1024:
                raise ValueError("TTS audio too large")
            self.pcm.extend(pcm)
            self.fill()

    def fill(self):
        rate, channels, width = self.audio_format
        step = int(rate * 0.25) * channels * width
        limit = int(rate * 2) * channels * width
        while self.cursor < len(self.pcm) and self.buffered < limit:
            available = len(self.pcm) - self.cursor
            if available < step and not self.done:
                break
            size = min(step, available, limit - self.buffered)
            self.chunks.append(bytes(self.pcm[self.cursor:self.cursor + size]))
            self.cursor += size
            self.buffered += size

    def take(self):
        with self.condition:
            if not self.live or not self.chunks:
                return None
            pcm = self.chunks.popleft()
            self.buffered -= len(pcm)
            self.fill()
            self.condition.notify_all()
            return pcm


def sse_events(response, deadline, check):
    fields = []
    total = 0
    while True:
        check()
        if time.monotonic() > deadline:
            raise TimeoutError("TTS stream deadline")
        line = response.readline(2 * 1024 * 1024 + 1)
        total += len(line)
        if len(line) > 2 * 1024 * 1024 or total > 70 * 1024 * 1024:
            raise ValueError("TTS stream too large")
        if not line:
            if fields:
                yield b"\n".join(fields)
            return
        line = line.rstrip(b"\r\n")
        if not line:
            if fields:
                yield b"\n".join(fields)
                fields = []
        elif line.startswith(b"data:"):
            fields.append(line[5:].lstrip(b" "))


def receive(response, protocol, session, timeout, log):
    # Each adapter declares its documented raw format, independently of the player.
    formats = {"dashscope": (24000, 1, 2), "mimo": (24000, 1, 2),
               "deepseek": (24000, 1, 2)}
    audio_format = formats[protocol]
    complete = False
    received_bytes = 0
    carry = b""
    deadline = time.monotonic() + timeout
    if protocol == "deepseek":
        def raw_chunks():
            while True:
                session.check()
                if time.monotonic() > deadline:
                    raise TimeoutError("TTS stream deadline")
                chunk = response.read1(12000)
                if not chunk:
                    return
                yield chunk
        values = raw_chunks()
    else:
        values = sse_events(response, deadline, session.check)
    for value in values:
        if protocol == "deepseek":
            received_bytes += len(value)
            encoded = base64.b64encode(value)
        else:
            if value == b"[DONE]":
                break
            event = json.loads(value)
            if event.get("code") or event.get("error"):
                raise RuntimeError("TTS stream provider error")
            if protocol == "dashscope":
                output = event.get("output") or {}
                encoded = (output.get("audio") or {}).get("data")
                complete = complete or output.get("finish_reason") == "stop"
            else:
                choices = event.get("choices") or []
                choice = choices[0] if choices else {}
                encoded = ((choice.get("delta") or {}).get("audio") or {}).get("data")
                reason = choice.get("finish_reason")
                if reason and reason != "stop":
                    raise ValueError("TTS synthesis stopped early")
                complete = complete or reason == "stop"
        if encoded:
            chunk = base64.b64decode(encoded, validate=True)
            carry += chunk
            frame = audio_format[1] * audio_format[2]
            size = len(carry) // frame * frame
            first = session.first is None
            session.feed(carry[:size], audio_format)
            carry = carry[size:]
            if first and session.first is not None:
                log("first_audio", session)
    session.check()
    if protocol == "deepseek":
        expected = response.headers.get("Content-Length")
        if expected is not None:
            complete = received_bytes == int(expected)
        else:
            complete = bool(getattr(response, "chunked", False))
    if not complete or not session.pcm or carry:
        raise ValueError("Incomplete TTS stream")
    log("received", session)
    return wav_bytes(bytes(session.pcm), audio_format)
