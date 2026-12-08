"""Speech engines, their requirements and model pins: the single source of every threshold.

Resources, recovery, config, safety and the admin panel read these numbers, so the panel
and the runtime cannot disagree. Standard library only.
"""

import math
from dataclasses import dataclass
from typing import Literal

EngineId = Literal[
    "whistle",
    "nemotron-en",
    "nemotron-multilingual",
    "cohere-transcribe-2-nano",
]
DEFAULT_ENGINE: EngineId = "whistle"
MIB = 1024 * 1024
# Native streams on a shared engine host. A speaker's stream opens at its first admitted
# speech, stays open across short pauses and closes after StreamTranscriber.STREAM_IDLE_S
# (60 s) of silence, so this bounds the people who spoke in the last minute, not everyone
# in the call: a 13th person speaking within the same minute is refused ("Too many open
# caption streams") until someone's stream idles out. It was safety.max_tracks (10) plus a
# margin of 2. Raising it raises the memory floor by stream_mib per stream (see _SHARED).
MAX_STREAMS = 12
# Memory is measured (local/stt-eval/resources/specs.md, 2026-10-15, and Cohere Nano Q4_K
# cgroup v2 runs, 2026-12-08): resident 944-947 MiB after load (nemotron-en), 957-965 MiB
# (nemotron-multilingual), 338 MiB idle / 537 MiB active peak (cohere-transcribe-2-nano).
# CPU comes from a harness at 1.3x speed, not yet from a Cassini capacity run, so it stays
# provisional. Shown on the settings page: when the requirements were measured and which
# figures are still estimates (engine cards mark the affected engines with provisional).
MEASURED_ON = "2026-12-08"
ESTIMATED = ("cpu",)
# One CPU of every budget stays with the main process (D-930): it serves HTTP and Talk
# signalling, decodes every speaker's audio and runs Silero voice detection on it
# (transcriber.SpeechGate), supervises the engine and ticks the resource monitor each second.
# An engine whose threads take the whole budget starves all of that.
MAIN_PROCESS_CPUS = 1
# A Whistle worker runs CASSINI_WHISTLE_THREADS threads (2 by default: Dockerfile, pool.py).
WHISTLE_WORKER_CPUS = 2

# Cassini's own mirror of the sherpa-onnx exports: one seekable Zstandard object per file,
# content-addressed by its compressed sha256, immutable and resumable. Its request logs, with
# the User-Agent below, are how we count installs.
DIST_URL = "https://dist.gocassini.com/models/files/"
LANGUAGES = ("en", "de", "fr", "es", "it", "nl", "pl")
COHERE_LANGUAGES = (
    "en",
    "de",
    "fr",
    "es",
    "it",
    "nl",
    "pl",
    "pt",
    "el",
    "ar",
    "zh",
    "ja",
    "ko",
    "vi",
)
NEMOTRON_MULTILINGUAL_LANGUAGES = (
    "en",
    "de",
    "fr",
    "es",
    "it",
    "nl",
    "pl",
    "pt",
    "el",
    "ar",
    "zh",
    "ja",
    "ko",
    "vi",
    "uk",
    "ru",
    "bg",
    "cs",
    "da",
    "et",
    "fi",
    "he",
    "hi",
    "hr",
    "hu",
    "lt",
    "lv",
    "no",
    "ro",
    "sk",
    "sl",
    "sv",
    "th",
    "tr",
)
COHERE_NANO_GGUF_URL = (
    "https://huggingface.co/cstr/cohere-transcribe-2.0-nano-GGUF/resolve/"
    "9a191d6b52e9f34aeb69411cb801c0ec4931f857/cohere-transcribe-2-nano-q4_k.gguf"
)


@dataclass(frozen=True)
class ModelFile:
    name: str
    sha256: str  # of the installed (decompressed) file
    size: int
    zst_sha256: str = ""  # of the .zst object; checked before a byte of it is decoded
    zst_bytes: int = 0  # exact Content-Length of the .zst object
    raw_url: str | None = None  # direct uncompressed URL at a pinned revision

    @property
    def compressed(self) -> bool:
        return self.raw_url is None

    @property
    def url(self) -> str:
        if self.raw_url is not None:
            return self.raw_url
        return f"{DIST_URL}{self.zst_sha256}/{self.name}.zst"

    @property
    def download_sha256(self) -> str:
        return self.zst_sha256 if self.compressed else self.sha256

    @property
    def download_bytes(self) -> int:
        return self.zst_bytes if self.compressed else self.size


@dataclass(frozen=True)
class ModelAsset:
    model: str  # model id in https://dist.gocassini.com/manifest.json or upstream repo
    files: tuple[ModelFile, ...]

    @property
    def url(self) -> str:
        """The first (largest) file, which the reachability probe HEADs."""
        return self.files[0].url

    @property
    def source(self) -> str:
        if all(f.compressed for f in self.files):
            return DIST_URL
        return self.files[0].url.rsplit("/", 1)[0] + "/"

    @property
    def download_bytes(self) -> int:
        return sum(f.download_bytes for f in self.files)

    @property
    def extracted_bytes(self) -> int:
        return sum(f.size for f in self.files)


@dataclass(frozen=True)
class License:
    id: str
    name: str
    url: str
    version: str  # license text version shown to administrators
    text_file: str  # relative to the repository root
    notice: str | None  # exact notice text that must travel with the weights
    requires_acknowledgement: bool
    summary: tuple[str, ...]


@dataclass(frozen=True)
class Requirements:
    min_memory_mib: int
    recommended_memory_mib: int
    engine_cpus: int  # the engine's own; its minimum budget adds MAIN_PROCESS_CPUS
    cpu_flags: tuple[str, ...]  # required /proc/cpuinfo flags on x86_64
    base_mib: int
    model_mib: int
    stream_mib: int
    batch_mib: int
    max_batch: int
    start_timeout_s: float
    provisional: bool


@dataclass(frozen=True)
class Engine:
    id: EngineId
    name: str
    kind: Literal["worker_pool", "shared_host"]
    summary: str
    languages: tuple[str, ...]
    automatic_language: bool  # False: "auto" is accepted but means languages[0]
    meeting_wer: float | None  # on our English standup windows
    accuracy_note: str
    asset: ModelAsset | None  # None: bundled in the image
    license: License
    requirements: Requirements
    host_module: str | None = None
    streaming_mode: str = ""
    language_note: str = ""
    best_for: tuple[str, ...] = ()
    tradeoffs: tuple[str, ...] = ()


def _asset(model, files):
    return ModelAsset(model=model, files=tuple(ModelFile(*f) for f in files))


# Encoders are Cassini's 560 ms ONNX exports of NVIDIA's .nemo checkpoints quantized with
# the 29 depthwise and /pre_encode/ subsampling convolutions kept in fp32 (D-925,
# k2-fsa/sherpa-onnx#4179). Decoders, joiners and tokens come unchanged from the sherpa-onnx
# release archives (sherpa-onnx-nemotron-speech-streaming-en-0.6b-560ms-int8-2026-04-25.tar.bz2
# and sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-560ms-int8-2026-06-11.tar.bz2).
NEMOTRON_EN_ASSET = _asset(
    "nemotron-speech-streaming-en-0.6b-int8-v2",
    (
        (
            "encoder.int8.onnx",
            "bf223b98e59faae4c3871663de130039c2273dd82da1ac81eb6a093ee66cbfc0",
            653930107,
            "afc82e33524a8d0aa2713ba4f5d7b48163f8b4a0a9e9adfe65d99ecd91f40481",
            439348396,
        ),
        (
            "decoder.int8.onnx",
            "0be9702c2f427a2b6bb241d298e0d3836a558de1f5b9fd3018f1cce6e2b3fa98",
            7257753,
            "caf4a8887d81bdb5b2f75de794f4376a5700c5582b838a2480b4cc12da437beb",
            5105864,
        ),
        (
            "joiner.int8.onnx",
            "a35eac38a22ebceb04d230ed7afe0d68f446ba6914a036b97f14fece95967e23",
            1735862,
            "93b5acec2df4497cd116248b1125f0a545a3cf00c24929756b39fb6a2bbac44a",
            1078167,
        ),
        (
            "tokens.txt",
            "dc0b4584ab2e4ddbf888425c076c61b736e7356a015250db7d307e6f1a8188ff",
            8952,
            "7d095b3bcac882b3a2f32df66e2d989935e9a43b4a3e8586f2a5ca77daeeae3b",
            4742,
        ),
    ),
)
NEMOTRON_MULTILINGUAL_ASSET = _asset(
    "nemotron-3.5-asr-streaming-0.6b-int8-v2",
    (
        (
            "encoder.int8.onnx",
            "2ba9902fff5bbe4a792fcbbcc12a1858ae8969c654feb89205a36531d60e05a6",
            658611969,
            "17205ad40fd388a4223b848fdd725d0d03b5fa42275b436b0ec700083a76b556",
            439393595,
        ),
        (
            "decoder.int8.onnx",
            "19f9c98fc6d0a2c33a65a43b36fdb2e914c26c0aa9764be3aebc502a1e982fb0",
            14978075,
            "e0ab803b260711c37e0a4bd96ae32cd114d4bfd93a94fe704c83e791ca5f6302",
            11269868,
        ),
        (
            "joiner.int8.onnx",
            "4101c7c679a0bc30483794b27a059e34e79232aa2068d78d51231a22c8b0d7ce",
            9504438,
            "7c4f98bb9fac85528efda39ef8c32b4797e036e15462afd6278d7d44184013f6",
            5712589,
        ),
        (
            "tokens.txt",
            "729cc103155bafa785f9cd45746cd41cabe97eab7182fc04d594129587958f8a",
            131440,
            "dcd0b9649b5aac460711bd7a63adbaad5b9f92e2c2f02cb0170e09b86d533bb3",
            69977,
        ),
    ),
)
COHERE_NANO_ASSET = ModelAsset(
    model="cohere-transcribe-2.0-nano-q4_k",
    files=(
        ModelFile(
            name="cohere-transcribe-2-nano-q4_k.gguf",
            sha256="8371a9b6f043166d2775094de78bf070f949959abb5739be247c5300b8deb3b6",
            size=283641920,
            raw_url=COHERE_NANO_GGUF_URL,
        ),
    ),
)

APACHE = License(
    id="Apache-2.0",
    name="Apache License 2.0",
    url="https://www.apache.org/licenses/LICENSE-2.0",
    version="2.0",
    text_file="LICENSES/Apache-2.0.txt",
    notice=None,
    requires_acknowledgement=False,
    summary=("Bundled with Cassini Live.",),
)
COHERE_APACHE = License(
    id="Apache-2.0",
    name="Apache License 2.0",
    url="https://www.apache.org/licenses/LICENSE-2.0",
    version="2.0",
    text_file="LICENSES/Apache-2.0.txt",
    notice=(
        "CohereLabs/cohere-transcribe-2.0-nano by Cohere, converted to 4-bit Q4_K GGUF in "
        "cstr/cohere-transcribe-2.0-nano-GGUF. Licensed under Apache-2.0."
    ),
    requires_acknowledgement=False,
    summary=(
        "Permissive open-source license: commercial and non-commercial use allowed.",
        "Includes an express patent grant from contributors.",
        "Keep the license and attribution notice with the model file.",
    ),
)
NVIDIA_NOTICE = "Licensed by NVIDIA Corporation under the NVIDIA Open Model License"
NVIDIA_OML = License(
    id="NVIDIA-OML",
    name="NVIDIA Open Model License",
    url="https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/",
    version="2025-10-24",
    text_file="LICENSES/NVIDIA-Open-Model-License.txt",
    notice=NVIDIA_NOTICE,
    requires_acknowledgement=False,
    summary=(
        "Free for commercial and non-commercial use.",
        "NVIDIA may update the license; later versions apply to continued use.",
        "It ends if you bypass the model's safety guardrails or sue over the model.",
        "You are responsible for the captions it produces.",
        "Use must follow NVIDIA's Trustworthy AI terms and export rules.",
        "You agree to indemnify NVIDIA for claims arising from your use or distribution.",
        "Captions you produce are not claimed by NVIDIA.",
        "Not legal advice. Read the full text.",
    ),
)
OPENMDW = License(
    id="OpenMDW-1.1",
    name="OpenMDW License 1.1",
    url="https://openmdw.ai/license/1-1/",
    version="1.1",
    text_file="LICENSES/OpenMDW-1.1.txt",
    notice=(
        "nvidia/nemotron-3.5-asr-streaming-0.6b by NVIDIA Corporation, exported to ONNX by "
        "the k2-fsa/sherpa-onnx project. Licensed under OpenMDW-1.1."
    ),
    requires_acknowledgement=False,
    summary=(
        "Permissive: no field-of-use limits, no copyleft.",
        "Keep the license and origin notices with the model files.",
        "Rights end if you start patent or copyright litigation over the model.",
    ),
)

# Shared-host floor: (base + model + stream * MAX_STREAMS + batch * max_batch) / 0.7, rounded
# up to 256 MiB: (192 + 1024 + 16*12 + 45*4) / 0.7 = 2269 -> 2304. The 0.7 covers a cold host
# restart, which briefly charges the model's page cache: about 1678 MiB = 73% (en) and 75%
# (multilingual), below the 80% trip. A 2048 floor would trip there. Host >= 2 x 2304 MiB.
_SHARED = dict(
    recommended_memory_mib=3072,
    engine_cpus=1,  # one recognizer thread
    cpu_flags=("avx2",),  # provisional: no AVX2-less measurement exists
    base_mib=192,  # supervisor measured at 123-155 MiB
    stream_mib=16,  # provisional; about 7 measured serially
    batch_mib=45,  # baseline: batched activation arena
    max_batch=4,
    start_timeout_s=120,  # cold disk; 3-5 s warm
    provisional=True,
)

ENGINES: dict[str, Engine] = {
    "whistle": Engine(
        id="whistle",
        name="Whistle",
        kind="worker_pool",
        summary=(
            "Light and bundled offline. Seven European languages with automatic detection; "
            "lowest memory use, highest word error rate."
        ),
        languages=LANGUAGES,
        automatic_language=True,
        meeting_wer=0.19,
        accuracy_note="Word error rate on our recorded English meetings; lower is better.",
        asset=None,
        license=APACHE,
        streaming_mode="Per-utterance workers",
        language_note="7 Western/Central European languages; no Ukrainian, Asian or Arabic.",
        best_for=(
            "Servers under 1.25 GiB container memory or older CPUs without AVX2.",
            "Air-gapped deployments that cannot download model weights.",
        ),
        tradeoffs=(
            "Highest word error rate (19.0% on English meetings; 42.7% on Italian).",
            "Needs 2 CPUs per worker process (3 CPUs minimum container budget).",
        ),
        requirements=Requirements(
            min_memory_mib=576,  # memory_floor_mib at one worker
            recommended_memory_mib=2048,
            engine_cpus=WHISTLE_WORKER_CPUS,  # one worker
            cpu_flags=(),
            base_mib=384,
            model_mib=192,  # per worker process
            stream_mib=0,
            batch_mib=0,
            max_batch=1,
            start_timeout_s=30,
            provisional=False,
        ),
    ),
    "nemotron-en": Engine(
        id="nemotron-en",
        name="Nemotron English",
        kind="shared_host",
        host_module="cassini_live.engine_host",
        summary=(
            "Native 560 ms causal streaming for English-only calls, with steady word-by-word "
            "live previews."
        ),
        languages=("en",),
        automatic_language=False,
        meeting_wer=0.086,
        accuracy_note="Word error rate on our recorded English meetings; lower is better.",
        asset=NEMOTRON_EN_ASSET,
        license=NVIDIA_OML,
        streaming_mode="560 ms causal streaming",
        language_note="English only.",
        best_for=(
            "English-only calls where live partial captions must never revise earlier words.",
            "Multi-speaker calls with 3–4 simultaneous speakers on 3+ CPUs.",
        ),
        tradeoffs=(
            "English only, and 60% more word errors than Cohere Nano (8.6% vs 5.3%).",
            "Needs 2.25 GiB container memory (nearly double Cohere Nano) under NVIDIA OML.",
        ),
        requirements=Requirements(min_memory_mib=2304, model_mib=1024, **_SHARED),
    ),
    "nemotron-multilingual": Engine(
        id="nemotron-multilingual",
        name="Nemotron Multilingual",
        kind="shared_host",
        host_module="cassini_live.engine_host",
        summary=(
            "Broadest language coverage (34 languages, including Ukrainian) with steady "
            "560 ms causal streaming."
        ),
        languages=NEMOTRON_MULTILINGUAL_LANGUAGES,
        automatic_language=True,
        meeting_wer=0.128,
        accuracy_note=(
            "Word error rate on our recorded English meetings; 28.8% on our Italian meeting."
        ),
        asset=NEMOTRON_MULTILINGUAL_ASSET,
        license=OPENMDW,
        streaming_mode="560 ms causal streaming",
        language_note=(
            "34 languages (40 locales), including Ukrainian, Russian, Czech, Nordic, Baltic, "
            "Turkish, Hebrew, Hindi and Thai."
        ),
        best_for=(
            "Calls in Ukrainian, Czech, Russian, Swedish, Finnish, Romanian, Turkish, Hebrew, "
            "Hindi or other languages outside Cohere Nano's 14.",
            "Steady, low-flicker causal partial previews across up to 4 simultaneous speakers.",
        ),
        tradeoffs=(
            "More than twice as many word errors as Cohere Nano on shared languages "
            "(12.8% vs 5.3% on English meetings; 28.8% vs 11.7% on Italian).",
            "Needs 2.25 GiB container memory (3.0 GiB recommended).",
        ),
        requirements=Requirements(min_memory_mib=2304, model_mib=1056, **_SHARED),
    ),
    "cohere-transcribe-2-nano": Engine(
        id="cohere-transcribe-2-nano",
        name="Cohere Transcribe 2 Nano",
        kind="shared_host",
        host_module="cassini_live.cohere_host",
        summary=(
            "Most accurate overall and half Nemotron's memory. Fourteen languages on a "
            "lightweight C++ runtime (4-bit Q4_K, Apache 2.0)."
        ),
        languages=COHERE_LANGUAGES,
        automatic_language=True,
        meeting_wer=0.053,
        accuracy_note=(
            "Word error rate on our recorded English meetings; 11.7% on our Italian meeting."
        ),
        asset=COHERE_NANO_ASSET,
        license=COHERE_APACHE,
        streaming_mode="Rolling window re-decode",
        language_note=(
            "14 languages (Western/Southern Europe, Polish, Greek, Arabic, Chinese, Japanese, "
            "Korean, Vietnamese); missing Ukrainian and other Eastern/Northern European languages."
        ),
        best_for=(
            "Highest transcription accuracy (5.3% English WER, 11.7% Italian WER) with "
            "natural punctuation and capitalization.",
            "Smaller servers (1.25 GiB container memory minimum, 271 MiB download) and "
            "deployments requiring Apache 2.0.",
        ),
        tradeoffs=(
            "Does not support Ukrainian, Russian, Czech, Nordic, Baltic, Turkish, Hebrew or "
            "Hindi — choose Nemotron Multilingual if your calls use those languages.",
            "Re-decodes rolling speech windows for live previews, so in-progress partial words "
            "may revise slightly before settling into the final line.",
        ),
        # Shared-host floor: (192 + 576 + 2*12) / 0.7 = 1131 -> 1280 MiB (1.25 GiB).
        requirements=Requirements(
            min_memory_mib=1280,
            recommended_memory_mib=2048,
            engine_cpus=1,
            cpu_flags=("avx2",),
            base_mib=192,
            model_mib=576,
            stream_mib=2,
            batch_mib=0,
            max_batch=1,
            start_timeout_s=60,
            provisional=True,
        ),
    ),
}


def get(engine_id: str) -> Engine:
    return ENGINES[engine_id]


def memory_floor_mib(engine_id: str, workers: int) -> int:
    engine = get(engine_id)
    if engine.kind == "worker_pool":
        return 384 + 192 * workers
    return engine.requirements.min_memory_mib


def min_cpu_budget(engine_id: str) -> int:
    """The smallest CPU budget the engine runs on: its own CPUs and the main process's."""
    return get(engine_id).requirements.engine_cpus + MAIN_PROCESS_CPUS


def worker_ceiling(engine_id: str, effective_cpus: float) -> int:
    """Workers (Whistle) or seats (shared host) for a budget. Below min_cpu_budget the
    engine is refused (resources.static_problem) before anything is sized with this."""
    engine = get(engine_id)
    spare = math.floor(effective_cpus + 1e-9) - MAIN_PROCESS_CPUS
    if engine.kind == "worker_pool":
        # A worker is held per stretch of speech and handed on after 2 s when someone waits
        # (transcriber.py), so speakers take turns on one worker.
        return min(4, max(1, spare // WHISTLE_WORKER_CPUS))
    # Two speakers per recognizer thread (0.8.0 Decision 2): the 1.3x harness failed every
    # 3-speaker cell at one thread and passed 4 at two, failing 5 (stt-eval results.md
    # 118-126, 133-141). Staging (2 CPUs, 1 thread) therefore seats 2 until a 1.0x run there
    # says otherwise. Admission still sheds on live lag below this ceiling.
    return min(4, 2 * engine_threads(effective_cpus))


def engine_threads(effective_cpus: float) -> int:
    """Recognizer threads for a shared host, leaving MAIN_PROCESS_CPUS of the budget to the
    main process: threads equal to the quota stalled on staging (2 CPUs)."""
    return max(1, min(4, math.floor(effective_cpus + 1e-9) - MAIN_PROCESS_CPUS))


def download_disk_bytes(engine_id: str, partial_bytes: int = 0) -> int:
    return asset_disk_bytes(get(engine_id).asset, partial_bytes)


def asset_disk_bytes(asset: ModelAsset | None, partial_bytes: int = 0) -> int:
    """Free space a download still needs: the rest of the download objects, which stay until
    the install, the unpacked/staged files and a margin."""
    if asset is None:
        return 0
    return asset.download_bytes - partial_bytes + asset.extracted_bytes + 256 * MIB
