"""Real Cohere Transcribe 2 Nano Q4_K GGUF through the C++ engine host.

Never in the default unit test run. Run inside a capped cgroup scope:

    CASSINI_TEST_COHERE_DIR=/path/to/model_dir \\
      systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 \\
      uv run --frozen pytest -m integration tests/test_cohere_integration.py -q -s
"""

import asyncio
import os
from pathlib import Path

import numpy as np
import pytest

from cassini_live import catalog
from cassini_live.calibration import scenario, speech_fixture, word_error_rate
from cassini_live.cohere_host import MODEL_FILE
from cassini_live.engines.shared import EngineStreamError, SharedEngine

FIXTURES = Path(__file__).parents[1] / "cassini_live" / "fixtures"


def capped() -> bool:
    try:
        path = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
        group = Path("/sys/fs/cgroup") / path.lstrip("/")
        memory = (group / "memory.max").read_text().strip()
        swap = (group / "memory.swap.max").read_text().strip()
    except (OSError, IndexError):
        return False
    return memory != "max" and int(memory) <= 3 * 1024**3 and swap == "0"


MODEL_DIR = os.environ.get("CASSINI_TEST_COHERE_DIR")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not MODEL_DIR, reason="CASSINI_TEST_COHERE_DIR is not set"),
    pytest.mark.skipif(
        bool(MODEL_DIR) and not (Path(MODEL_DIR) / MODEL_FILE).is_file(),
        reason=f"{MODEL_FILE} is absent in CASSINI_TEST_COHERE_DIR",
    ),
    pytest.mark.skipif(not capped(), reason="needs a cgroup with MemoryMax<=3G and no swap"),
]


async def started(threads: int = 2, **kwargs) -> SharedEngine:
    shared = SharedEngine(
        catalog.get("cohere-transcribe-2-nano"),
        Path(MODEL_DIR),
        size=2,
        threads=threads,
        **kwargs,
    )
    await shared.start()
    return shared


async def transcribe(stream, samples, end: str) -> tuple[list[str], str]:
    partials = []
    for offset in range(0, len(samples), 16000):
        res = await stream.audio(samples[offset : offset + 16000])
        if res.get("pending"):
            partials.append(res["pending"])
    final = (await getattr(stream, end)())["text"]
    return partials, final


async def test_cohere_cpp_host_accuracy_memory_silence_and_reaping():
    shared = await started(threads=2, ready_timeout=60)
    try:
        assert shared.rss_mib is not None and shared.rss_mib < 500
        speech = await shared.open_stream("en")
        silence = await shared.open_stream("auto")
        audio = speech_fixture()
        (partials, text), (_, quiet) = await asyncio.gather(
            transcribe(speech, audio, "finish"),
            transcribe(silence, np.zeros(len(audio), dtype="<f4"), "finish"),
        )
        reference = (FIXTURES / "jfk.txt").read_text()
        wer = word_error_rate(reference, text)
        print(f"\nRSS after load (MiB): {shared.rss_mib}, WER: {wer:.4f}\nFinal: {text!r}")
        print(f"Partials ({len(partials)}): {partials[:3]} ... {partials[-1:]}")
        assert partials, "expected live rolling partial previews"
        assert wer <= 0.05, text
        assert not quiet.strip()
        with pytest.raises(EngineStreamError, match="language"):
            await shared.open_stream("uk")
        pid = shared.process.process.pid
    finally:
        await shared.close()
    assert (
        not Path(f"/proc/{pid}").exists() or "zombie" not in Path(f"/proc/{pid}/status").read_text()
    )


async def test_cohere_calibration_passes_for_one_speaker():
    shared = await started(threads=2, ready_timeout=60)
    try:
        result = await scenario(shared, 1)
        print("\nCalibration 1-speaker:", result)
        assert result["passed"], result["reasons"]
    finally:
        await shared.close()
