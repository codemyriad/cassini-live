import hashlib
import os
import re
from pathlib import Path

import pytest

from zirmeto_live import catalog, config

ROOT = Path(__file__).resolve().parent.parent
NEMOTRON = ("nemotron-en", "nemotron-multilingual")
SHARED_HOSTS = (*NEMOTRON, "cohere-transcribe-2-nano")


@pytest.mark.parametrize("workers", [1, 2, 3, 4])
def test_whistle_memory_formulas_equal_the_previous_literals(workers):
    assert catalog.memory_floor_mib("whistle", workers) == 384 + 192 * workers
    assert catalog.download_disk_bytes("whistle") == 0


def test_engines_keep_one_cpu_of_the_budget_for_the_main_process():
    # D-930: a 2-thread Whistle worker plus the main process, or a 1-thread Nemotron plus it.
    assert catalog.min_cpu_budget("whistle") == 3
    assert all(catalog.min_cpu_budget(e) == 2 for e in SHARED_HOSTS)
    # Whistle workers of 2 CPUs each fill the budget left after the main process's CPU:
    # 1 worker at the runbook's --cpus=4 and every capped default budget.
    budgets = (3, 3.9, 4, 5, 6, 7, 8, 9, 40)
    assert [catalog.worker_ceiling("whistle", b) for b in budgets] == [1, 1, 1, 2, 2, 3, 3, 4, 4]


@pytest.mark.parametrize("engine_id", NEMOTRON)
def test_shared_host_floor_and_ceiling(engine_id):
    # Two seats per recognizer thread (Decision 2); threads leave one CPU of the quota free.
    assert [catalog.worker_ceiling(engine_id, c) for c in (1, 2, 3, 4, 8)] == [2, 2, 4, 4, 4]
    assert catalog.worker_ceiling(engine_id, 0.5) == 2
    assert catalog.memory_floor_mib(engine_id, 1) == catalog.memory_floor_mib(engine_id, 4) == 2304
    asset = catalog.get(engine_id).asset
    assert catalog.download_disk_bytes(engine_id, 1000) == (
        asset.download_bytes - 1000 + asset.extracted_bytes + 256 * catalog.MIB
    )


def test_engine_threads_leave_one_cpu_of_the_quota_free():
    quotas = (0.5, 1, 1.5, 2, 3, 4, 8)
    assert [catalog.engine_threads(c) for c in quotas] == [1, 1, 1, 1, 2, 3, 4]


@pytest.mark.parametrize("engine_id", ("nemotron-en", "cohere-transcribe-2-nano"))
def test_shared_host_floor_matches_its_derivation(engine_id):
    r = catalog.get(engine_id).requirements
    streams = r.stream_mib * catalog.MAX_STREAMS + r.batch_mib * r.max_batch
    steady = r.base_mib + r.model_mib + streams
    assert r.min_memory_mib == -(-int(steady / 0.7) // 256) * 256


def test_engines_are_consistent():
    assert catalog.DEFAULT_ENGINE in catalog.ENGINES
    assert list(catalog.ENGINES) == [
        "whistle",
        "nemotron-en",
        "nemotron-multilingual",
        "cohere-transcribe-2-nano",
    ]
    for engine_id, engine in catalog.ENGINES.items():
        assert engine.id == engine_id and catalog.get(engine_id) is engine
        assert set(engine.languages) <= set(config.LANGUAGE_NAMES)
        # Memory is measured; CPU stays provisional until a Zirmeto Live capacity run.
        assert engine.requirements.provisional or engine_id == "whistle"
        assert engine.streaming_mode and engine.language_note
        assert engine.best_for and engine.tradeoffs
    assert catalog.get("nemotron-en").languages == ("en",)
    assert not catalog.get("nemotron-en").automatic_language
    cohere = catalog.get("cohere-transcribe-2-nano")
    assert cohere.automatic_language and len(cohere.languages) == 14
    assert "uk" not in cohere.languages and "uk" in catalog.get("nemotron-multilingual").languages
    assert cohere.requirements.min_memory_mib == 1280
    assert cohere.host_module == "zirmeto_live.cohere_host"
    with pytest.raises(KeyError):
        catalog.get("nope")


def test_cohere_nano_gguf_pin():
    cohere = catalog.get("cohere-transcribe-2-nano")
    asset = cohere.asset
    assert len(asset.files) == 1
    (gguf,) = asset.files
    assert gguf.name == "cohere-transcribe-2-nano-q4_k.gguf"
    assert re.fullmatch(r"[0-9a-f]{64}", gguf.sha256) and gguf.size == 283641920
    assert re.fullmatch(r"[0-9a-f]{64}", gguf.zst_sha256) and gguf.zst_bytes == 266282160
    assert gguf.url == (
        f"https://dist.gocassini.com/models/files/{gguf.zst_sha256}/{gguf.name}.zst"
    )
    assert asset.download_bytes == gguf.zst_bytes and asset.extracted_bytes == gguf.size


@pytest.mark.parametrize("engine_id", SHARED_HOSTS)
def test_model_pins(engine_id):
    asset = catalog.get(engine_id).asset
    assert asset.url == asset.files[0].url
    assert 0 < asset.download_bytes < asset.extracted_bytes
    names = [f.name for f in asset.files]
    if engine_id in NEMOTRON:
        assert names == ["encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"]
    else:
        assert names == ["cohere-transcribe-2-nano-q4_k.gguf"]
    for f in asset.files:
        assert re.fullmatch(r"[0-9a-f]{64}", f.sha256) and f.size > 0
        assert re.fullmatch(r"[0-9a-f]{64}", f.zst_sha256) and 0 < f.zst_bytes < f.size
        assert f.url == f"https://dist.gocassini.com/models/files/{f.zst_sha256}/{f.name}.zst"
    assert asset.extracted_bytes == sum(f.size for f in asset.files)
    assert catalog.get("whistle").asset is None


def test_license_files_and_exact_notices():
    for engine in catalog.ENGINES.values():
        assert (ROOT / engine.license.text_file).is_file()
        assert engine.license.summary
    nvidia = catalog.get("nemotron-en").license
    exact = "Licensed by NVIDIA Corporation under the NVIDIA Open Model License"
    assert nvidia.notice == exact
    # Licenses are shown, never accepted.
    assert not any(e.license.requires_acknowledgement for e in catalog.ENGINES.values())
    assert (ROOT / "LICENSES/NVIDIA-Open-Model-License-NOTICE.txt").read_text() == exact + "\n"
    assert "Last Modified: October 24, 2025" in (ROOT / nvidia.text_file).read_text()
    openmdw = catalog.get("nemotron-multilingual").license
    assert not openmdw.requires_acknowledgement
    assert "OpenMDW-1.1" in openmdw.notice and "nvidia/nemotron-3.5" in openmdw.notice
    assert "version 1.1" in (ROOT / openmdw.text_file).read_text()
    assert "Version 2.1" in (ROOT / "LICENSES/LGPL-2.1.txt").read_text()


REFERENCE = ROOT / "local/stt-eval/models"
# Local reference copies matching the dist.gocassini.com model IDs pinned in catalog.py.
REFERENCE_DIRS = {
    "nemotron-en": "nemotron-speech-streaming-en-0.6b-int8-v2",
    "nemotron-multilingual": "nemotron-3.5-asr-streaming-0.6b-int8-v2",
    "cohere-transcribe-2-nano": "cohere-transcribe-2.0-nano-q4_k",
}


@pytest.mark.integration
@pytest.mark.parametrize("engine_id", SHARED_HOSTS)
def test_reference_copies_match_the_pins(engine_id):
    """Reads about 650 MB per model; loads nothing, so it needs no memory cap."""
    asset = catalog.get(engine_id).asset
    root = Path(os.environ.get("ZIRMETO_REFERENCE_MODELS", REFERENCE))
    directory = root / REFERENCE_DIRS[engine_id]
    if not directory.is_dir():
        pytest.skip(f"{directory} is absent")
    for f in asset.files:
        digest = hashlib.sha256()
        with (directory / f.name).open("rb") as source:
            while block := source.read(1 << 20):
                digest.update(block)
        assert (digest.hexdigest(), (directory / f.name).stat().st_size) == (f.sha256, f.size)
