import base64
import io
import json
import queue
import threading

import numpy as np
import pytest

from cassini_live import catalog, cohere_host
from cassini_live.engines.shared import SharedEngine
from tests.fakes_engine import FakeHostProcess, pcm

SECOND = np.full(cohere_host.RATE, 0.1, dtype="<f4")


class FakeCohereRecognizer:
    def __init__(self, *, detected="it", fail=False):
        self.detected = detected
        self.fail = fail
        self.calls: list[tuple[int, str]] = []

    def transcribe(self, pcm_samples: np.ndarray, *, language: str = "auto"):
        if self.fail:
            raise RuntimeError("boom")
        self.calls.append((len(pcm_samples), language))
        seconds = round(len(pcm_samples) / cohere_host.RATE, 2)
        tag = self.detected if language == "auto" else None
        return f"words-{seconds:g}s", tag


class CohereHarness:
    def __init__(self, recognizer=None, max_streams=12):
        self.recognizer = recognizer or FakeCohereRecognizer()
        self._in: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._out: queue.SimpleQueue[dict | None] = queue.SimpleQueue()
        self.exit_code = None

        def stdin():
            while (line := self._in.get()) is not None:
                yield line

        class Out:
            def __init__(self, out_q):
                self._q = out_q

            def write(self, text):
                for line in text.splitlines():
                    if line.strip():
                        self._q.put(json.loads(line))

            def flush(self):
                pass

        def run():
            options = cohere_host.Options("cohere-transcribe-2-nano", max_streams)
            self.exit_code = cohere_host.serve(stdin(), Out(self._out), self.recognizer, options)
            self._out.put(None)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def send(self, message: dict) -> None:
        self._in.put(json.dumps(message) + "\n")

    def receive(self, timeout: float = 2.0):
        return self._out.get(timeout=timeout)

    def call(self, message: dict):
        self.send(message)
        return self.receive()

    def close(self) -> None:
        self._in.put('{"type":"quit"}\n')
        self._in.put(None)
        self._thread.join(timeout=2)


@pytest.fixture
def host():
    harness = CohereHarness()
    yield harness
    harness.close()


def test_stream_lifecycle_and_rolling_partials(host):
    assert host.call({"type": "open", "id": 1, "language": "en"}) == {"type": "opened", "id": 1}
    first = host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
    assert first["type"] == "result" and first["id"] == 1
    assert first["result"] == {"text": "", "pending": "words-1s"}
    assert set(first) == {"type", "id", "result", "waitMs", "decodeMs"}

    # Single active speaker decodes every 1 s chunk.
    second = host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
    assert second["result"] == {"text": "", "pending": "words-2s"}

    committed = host.call({"type": "commit", "id": 1})
    assert committed["result"] == {"text": "words-2s", "pending": ""}

    # Next utterance starts with an empty segment buffer on the same open stream.
    next_turn = host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
    assert next_turn["result"] == {"text": "", "pending": "words-1s"}
    finished = host.call({"type": "finish", "id": 1})
    assert finished["result"] == {"text": "words-1s", "pending": ""}

    # Stream is closed after finish.
    assert host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})["code"] == "protocol"


def test_multi_speaker_adaptive_cadence_skips_odd_second_redecodes(host):
    host.call({"type": "open", "id": 1, "language": "en"})
    host.call({"type": "open", "id": 2, "language": "en"})

    # First chunk of each speaker decodes immediately for fast first-caption latency.
    assert host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})["result"]["pending"] == (
        "words-1s"
    )
    assert host.call({"type": "audio", "id": 2, "pcm": pcm(SECOND)})["result"]["pending"] == (
        "words-1s"
    )
    assert len(host.recognizer.calls) == 2

    # With 2 active streams, the 2nd second reuses the previous partial (0 extra decodes),
    # and the 3rd second (2 s accumulated since last partial) triggers a fresh re-decode.
    r2 = host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
    assert r2["result"]["pending"] == "words-1s"
    assert len(host.recognizer.calls) == 2

    r3 = host.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
    assert r3["result"]["pending"] == "words-3s"
    assert len(host.recognizer.calls) == 3

    # Stream 2 had a 1 s chunk already fully decoded; adding a 2nd chunk under overlap skips
    # the odd-second partial, so commit decodes the full 2 s buffer once.
    r2_s2 = host.call({"type": "audio", "id": 2, "pcm": pcm(SECOND)})
    assert r2_s2["result"]["pending"] == "words-1s"
    assert len(host.recognizer.calls) == 3

    c2 = host.call({"type": "commit", "id": 2})
    assert c2["result"]["text"] == "words-2s"
    assert len(host.recognizer.calls) == 4

    # Stream 1's 3 s buffer was already fully decoded on r3 (<= 8 s preview window) and received
    # no new samples afterward, so commit reuses that full-segment result with 0 extra decodes.
    c1 = host.call({"type": "commit", "id": 1})
    assert c1["result"]["text"] == "words-3s"
    assert len(host.recognizer.calls) == 4


def test_empty_first_preview_still_throttles_under_multi_speaker_overlap():
    class EmptyFirstRecognizer(FakeCohereRecognizer):
        def transcribe(self, pcm_samples: np.ndarray, *, language: str = "auto"):
            self.calls.append((len(pcm_samples), language))
            return "", None

    harness = CohereHarness(recognizer=EmptyFirstRecognizer())
    try:
        harness.call({"type": "open", "id": 1, "language": "en"})
        harness.call({"type": "open", "id": 2, "language": "en"})
        assert harness.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})["result"][
            "pending"
        ] == ("")
        assert harness.call({"type": "audio", "id": 2, "pcm": pcm(SECOND)})["result"][
            "pending"
        ] == ("")
        assert len(harness.recognizer.calls) == 2
        # Even though pending is "", the first preview was attempted, so the 2nd second skips.
        assert harness.call({"type": "audio", "id": 1, "pcm": pcm(SECOND)})["result"][
            "pending"
        ] == ("")
        assert len(harness.recognizer.calls) == 2
    finally:
        harness.close()


def test_partial_window_and_max_segment_bounds():
    recognizer = FakeCohereRecognizer()
    replies = []
    h = cohere_host.Host(recognizer, cohere_host.Options(), replies.append)
    h.handle({"type": "open", "id": 1, "language": "en"})
    for _ in range(10):
        h.handle({"type": "audio", "id": 1, "pcm": pcm(SECOND)})
        h.step()
    # Partials cap the decoded rolling window to 8 s, while commit decodes the full 10 s segment.
    assert recognizer.calls[-1][0] == cohere_host.PARTIAL_WINDOW_SAMPLES
    h.handle({"type": "commit", "id": 1})
    h.step()
    assert recognizer.calls[-1][0] == 10 * cohere_host.RATE


def test_supported_cohere_languages_and_ukrainian_rejection():
    harness = CohereHarness(max_streams=3)
    try:
        # Cohere Nano supports Arabic and Chinese, but not Ukrainian.
        assert harness.call({"type": "open", "id": 1, "language": "uk"})["code"] == "language"
        assert harness.call({"type": "open", "id": 1, "language": "ar"})["type"] == "opened"
        assert harness.call({"type": "open", "id": 2, "language": "zh"})["type"] == "opened"
        assert harness.call({"type": "open", "id": 3, "language": "auto"})["type"] == "opened"
        assert harness.call({"type": "open", "id": 4, "language": "en"})["code"] == "limit"
        auto_res = harness.call({"type": "audio", "id": 3, "pcm": pcm(SECOND)})["result"]
        assert auto_res == {"text": "", "pending": "words-1s", "language": "it"}
    finally:
        harness.close()


@pytest.mark.parametrize(
    "message",
    [
        {"type": "audio", "id": 1, "pcm": pcm(np.zeros(16001))},
        {"type": "audio", "id": 1, "pcm": base64.b64encode(b"abc").decode()},
        {"type": "audio", "id": 1, "pcm": ""},
        {"type": "audio", "id": 1, "pcm": "!!!not-base64!!!"},
        {"type": "audio", "id": 1, "pcm": 12345},
        {"type": "audio", "id": 9, "pcm": pcm(SECOND)},
        {"type": "bogus", "id": 1},
        {"type": "open", "id": 1},
    ],
)
def test_invalid_requests_are_stream_errors(host, message):
    host.call({"type": "open", "id": 1})
    reply = host.call(message)
    assert reply["type"] == "error" and reply["id"] == message["id"]
    assert host.call({"type": "open", "id": 2}) == {"type": "opened", "id": 2}


def test_quit_eof_and_fatal_error():
    out = io.StringIO()
    options = cohere_host.Options()
    assert cohere_host.serve(['{"type":"quit"}\n'], out, FakeCohereRecognizer(), options) == 0
    bad = io.StringIO()
    lines = [
        '{"type":"open","id":1}\n',
        json.dumps({"type": "audio", "id": 1, "pcm": pcm(SECOND)}),
    ]
    assert cohere_host.serve(lines, bad, FakeCohereRecognizer(fail=True), options) == 1
    assert json.loads(bad.getvalue().splitlines()[-1]) == {
        "type": "error",
        "message": "RuntimeError",
    }


async def test_shared_engine_dispatches_to_cohere_host():
    hosts = []

    def factory():
        proc = FakeHostProcess()
        hosts.append(proc)
        return proc

    shared = SharedEngine(
        catalog.get("cohere-transcribe-2-nano"),
        "/models/cohere",
        size=2,
        threads=2,
        process_factory=factory,
    )
    await shared.start()
    try:
        (proc,) = hosts
        assert proc.argv[1:5] == [
            "-m",
            "cassini_live.cohere_host",
            "--engine",
            "cohere-transcribe-2-nano",
        ]
        assert "--max-batch" not in proc.argv and "--segments" not in proc.argv
        stream = await shared.open_stream("ar")
        assert proc.sent[0]["language"] == "ar"
        await stream.cancel()
    finally:
        await shared.close()
