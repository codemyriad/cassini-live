"""Shared Cohere Transcribe 2 Nano engine host via the CrispASR C++/ggml ABI.

Speaks the same private stdin/stdout JSON-lines protocol as `engine_host.py` so
`SharedEngine` and `StreamTranscriber` drive it unchanged. Each speaker's stream
accumulates uncommitted float32 audio for the current speech segment, emits adaptive
rolling-window partial previews (1 s cadence for a single active speaker, 2 s when
multiple speakers overlap), and decodes the full segment on `commit` or `finish`.
Native libraries load only inside `main()`, never in the supervisor.
"""

import argparse
import base64
import ctypes
import json
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .catalog import COHERE_LANGUAGES

RATE = 16000
PARTIAL_WINDOW_SAMPLES = 8 * RATE
MAX_SEGMENT_SAMPLES = 30 * RATE
SILENCE_PEAK_FLOOR = 1e-4
MODEL_FILE = "cohere-transcribe-2-nano-q4_k.gguf"
REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Options:
    engine: str = "cohere-transcribe-2-nano"
    max_streams: int = 12


class StreamError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _Stream:
    def __init__(self, language: str, order: int):
        self.language = language
        self.detected: str | None = None
        self.chunks: list[np.ndarray] = []
        self.samples = 0
        self.since_partial = 0
        self.pending = ""
        self.previewed = False
        self.preview_covered_full = False
        self.request: str | None = None
        self.order = order
        self.received: float | None = None

    def append(self, samples: np.ndarray) -> None:
        self.chunks.append(samples)
        self.samples += len(samples)
        self.since_partial += len(samples)
        self.preview_covered_full = False
        while self.samples > MAX_SEGMENT_SAMPLES and self.chunks:
            excess = self.samples - MAX_SEGMENT_SAMPLES
            head = self.chunks[0]
            if len(head) <= excess:
                self.samples -= len(head)
                self.chunks.pop(0)
            else:
                self.chunks[0] = head[excess:]
                self.samples -= excess

    def audio(self, tail_samples: int | None = None) -> np.ndarray:
        if not self.chunks:
            return np.empty(0, dtype="<f4")
        pcm = self.chunks[0] if len(self.chunks) == 1 else np.concatenate(self.chunks)
        if tail_samples is not None and len(pcm) > tail_samples:
            return pcm[-tail_samples:]
        return pcm

    def reset_segment(self) -> None:
        self.chunks.clear()
        self.samples = 0
        self.since_partial = 0
        self.pending = ""
        self.previewed = False
        self.preview_covered_full = False


class Host:
    def __init__(self, recognizer, options: Options, write):
        self.recognizer = recognizer
        self.options = options
        self.write = write
        self.streams: dict[int, _Stream] = {}
        self.order = 0

    @property
    def busy(self) -> bool:
        return any(s.request is not None for s in self.streams.values())

    def handle(self, message: dict) -> None:
        kind, sid = message.get("type"), message.get("id")
        if not isinstance(sid, int) or isinstance(sid, bool):
            raise ValueError("Request without a stream id")
        try:
            self._handle(kind, sid, message)
        except StreamError as error:
            self.streams.pop(sid, None)
            self.write({"type": "error", "id": sid, "code": error.code, "message": str(error)})

    def _handle(self, kind, sid: int, message: dict) -> None:
        if kind == "open":
            if sid in self.streams:
                raise StreamError("protocol", "Stream is already open")
            if len(self.streams) >= self.options.max_streams:
                raise StreamError("limit", "Too many open streams")
            language = message.get("language", "auto")
            if language != "auto" and language not in COHERE_LANGUAGES:
                raise StreamError("language", "Unsupported language")
            self.streams[sid] = _Stream(language, self.order)
            self.order += 1
            self.write({"type": "opened", "id": sid})
            return
        stream = self.streams.get(sid)
        if stream is None:
            raise StreamError("protocol", "Unknown stream")
        if kind == "cancel":
            del self.streams[sid]
            self.write({"type": "closed", "id": sid})
            return
        if stream.request is not None:
            raise StreamError("protocol", "A request is already outstanding on this stream")
        if kind == "audio":
            pcm_field = message.get("pcm", "")
            if not isinstance(pcm_field, str):
                raise StreamError("protocol", "Expected base64 PCM string")
            try:
                raw = base64.b64decode(pcm_field, validate=True)
            except ValueError as error:
                raise StreamError("protocol", "Invalid base64 PCM payload") from error
            if not raw or len(raw) % 4 or len(raw) > 4 * RATE:
                raise StreamError("protocol", "Expected 1 to 16000 float32 samples")
            stream.append(np.frombuffer(raw, dtype="<f4").copy())
        elif kind not in ("commit", "finish"):
            raise StreamError("protocol", "Unknown request")
        stream.request = kind
        stream.order = self.order
        self.order += 1
        stream.received = time.monotonic()

    def _should_decode_partial(self, stream: _Stream) -> bool:
        if stream.samples == 0:
            return False
        if not stream.previewed:
            return True
        active = sum(1 for s in self.streams.values() if s.samples > 0)
        cadence = RATE if active <= 1 else 2 * RATE
        return stream.since_partial >= cadence

    def step(self) -> None:
        pending = sorted(
            ((sid, s) for sid, s in self.streams.items() if s.request is not None),
            key=lambda item: item[1].order,
        )
        if not pending:
            return
        sid, stream = pending[0]
        kind, stream.request = stream.request, None
        started = time.monotonic()
        if kind == "audio":
            if self._should_decode_partial(stream):
                covered_full = stream.samples <= PARTIAL_WINDOW_SAMPLES
                text, tag = self.recognizer.transcribe(
                    stream.audio(PARTIAL_WINDOW_SAMPLES), language=stream.language
                )
                stream.pending = text
                stream.previewed = True
                stream.preview_covered_full = covered_full
                stream.since_partial = 0
                if tag in COHERE_LANGUAGES:
                    stream.detected = tag
            result = {"text": "", "pending": stream.pending}
        else:
            if stream.samples == 0:
                text, tag = "", None
            elif stream.preview_covered_full:
                text, tag = stream.pending, None
            else:
                text, tag = self.recognizer.transcribe(stream.audio(), language=stream.language)
            if tag in COHERE_LANGUAGES:
                stream.detected = tag
            result = {"text": text, "pending": ""}
            if kind == "finish":
                del self.streams[sid]
            else:
                stream.reset_segment()
        if stream.detected and stream.language == "auto":
            result["language"] = stream.detected
        done = time.monotonic()
        received = started if stream.received is None else stream.received
        timing = {
            "waitMs": round((started - received) * 1000),
            "decodeMs": round((done - started) * 1000),
        }
        self.write({"type": "result", "id": sid, "result": result, **timing})


# Native C ABI definitions (CrispASR src/cohere_v2.h, v0.8.57).


class _CohereV2Params(ctypes.Structure):
    _fields_ = [
        ("n_threads", ctypes.c_int),
        ("verbosity", ctypes.c_int),
        ("use_gpu", ctypes.c_bool),
        ("max_new_tokens", ctypes.c_int),
        ("word_timestamps", ctypes.c_bool),
        ("timestamp_mode", ctypes.c_int),
        ("beam_size", ctypes.c_int),
    ]


class _CohereV2Word(ctypes.Structure):
    _fields_ = [
        ("text", ctypes.c_char_p),
        ("t0", ctypes.c_float),
        ("t1", ctypes.c_float),
    ]


class _CohereV2Result(ctypes.Structure):
    _fields_ = [
        ("text", ctypes.c_char_p),
        ("language", ctypes.c_char * 16),
        ("n_tokens", ctypes.c_int),
        ("tokens", ctypes.POINTER(ctypes.c_int32)),
        ("token_logprobs", ctypes.POINTER(ctypes.c_float)),
        ("n_words", ctypes.c_int),
        ("words", ctypes.POINTER(_CohereV2Word)),
        ("align_error", ctypes.c_char_p),
    ]


def find_library_dir() -> Path:
    candidates = []
    if env_dir := os.environ.get("CASSINI_CRISPASR_DIR"):
        candidates.append(Path(env_dir))
    candidates.extend((Path("/opt/crispasr"), REPO_ROOT / "models" / "crispasr"))
    for directory in candidates:
        if (directory / "libcrispasr.so").exists():
            return directory
    raise FileNotFoundError("libcrispasr.so not found; run scripts/prepare_crispasr.py")


def _bind_library(lib_dir: Path) -> ctypes.CDLL:
    for dep in (
        "libgomp.so.1",
        "libgfortran.so.5",
        "libquadmath.so.0",
        "libblas.so.3",
        "libopenblas.so.0",
        "libggml-base.so",
        "libggml-base.so.1",
        "libggml-cpu.so",
        "libggml-cpu.so.1",
        "libggml.so",
        "libggml.so.1",
        "libwhisper.so",
    ):
        path = lib_dir / dep
        if path.exists():
            ctypes.CDLL(str(path), mode=ctypes.RTLD_GLOBAL)
    lib = ctypes.CDLL(str(lib_dir / "libcrispasr.so"))
    lib.cohere_v2_context_default_params.argtypes = []
    lib.cohere_v2_context_default_params.restype = _CohereV2Params
    lib.cohere_v2_init_from_file.argtypes = [ctypes.c_char_p, _CohereV2Params]
    lib.cohere_v2_init_from_file.restype = ctypes.c_void_p
    lib.cohere_v2_free.argtypes = [ctypes.c_void_p]
    lib.cohere_v2_free.restype = None
    lib.cohere_v2_transcribe_with_timestamps.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_bool,
    ]
    lib.cohere_v2_transcribe_with_timestamps.restype = ctypes.POINTER(_CohereV2Result)
    lib.cohere_v2_result_free.argtypes = [ctypes.POINTER(_CohereV2Result)]
    lib.cohere_v2_result_free.restype = None
    return lib


class CrispCohereRecognizer:
    def __init__(self, gguf_path: Path, *, threads: int = 1, lib_dir: Path | None = None):
        self.lib = _bind_library(lib_dir or find_library_dir())
        params = self.lib.cohere_v2_context_default_params()
        params.n_threads = int(threads)
        params.verbosity = 0
        params.use_gpu = False
        params.word_timestamps = False
        params.beam_size = 1
        self._ctx = self.lib.cohere_v2_init_from_file(str(gguf_path).encode("utf-8"), params)
        if not self._ctx:
            raise RuntimeError("Could not initialize Cohere Transcribe 2 Nano context")

    def close(self) -> None:
        if getattr(self, "_ctx", None):
            self.lib.cohere_v2_free(self._ctx)
            self._ctx = None

    def __del__(self) -> None:
        self.close()

    def transcribe(self, pcm: np.ndarray, *, language: str = "auto") -> tuple[str, str | None]:
        if len(pcm) == 0 or float(np.max(np.abs(pcm))) < SILENCE_PEAK_FLOOR:
            return "", None
        contiguous = np.ascontiguousarray(pcm, dtype=np.float32)
        ptr = contiguous.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        lang_bytes = None if language == "auto" else language.encode("utf-8")
        result_ptr = self.lib.cohere_v2_transcribe_with_timestamps(
            self._ctx, ptr, len(contiguous), lang_bytes, b"verbatim", False
        )
        if not result_ptr:
            raise RuntimeError("Native Cohere transcription returned null")
        try:
            raw_text = result_ptr.contents.text
            text = " ".join(raw_text.decode("utf-8", errors="replace").split()) if raw_text else ""
            raw_lang = bytes(result_ptr.contents.language).split(b"\x00", 1)[0]
            detected = raw_lang.decode("ascii", errors="ignore").strip().lower() or None
            if detected == "auto":
                detected = None
            return text, detected
        finally:
            self.lib.cohere_v2_result_free(result_ptr)


def serve(stdin, stdout, recognizer, options: Options) -> int:
    """Serve requests until quit or EOF. Returns the process exit code."""
    lock = threading.Lock()

    def write(message: dict) -> None:
        with lock:
            stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            stdout.flush()

    inbox: queue.SimpleQueue[str | None] = queue.SimpleQueue()

    def read() -> None:
        try:
            for line in stdin:
                inbox.put(line)
        finally:
            inbox.put(None)

    threading.Thread(target=read, daemon=True).start()
    host = Host(recognizer, options, write)
    ended = False
    try:
        while True:
            lines = []
            if not ended:
                try:
                    lines.append(inbox.get(block=not host.busy))
                    while True:
                        lines.append(inbox.get_nowait())
                except queue.Empty:
                    pass
            for line in lines:
                if line is None:
                    ended = True
                    break
                if not line.strip():
                    continue
                message = json.loads(line)
                if message.get("type") == "quit":
                    return 0
                host.handle(message)
            if ended and not host.busy:
                return 0
            host.step()
    except Exception as error:
        write({"type": "error", "message": type(error).__name__})
        return 1


def rss_mib() -> int | None:
    try:
        with open("/proc/self/status") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cassini_live.cohere_host")
    parser.add_argument("--engine", required=True, choices=("cohere-transcribe-2-nano",))
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--threads", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--max-streams", type=int, default=12)
    args = parser.parse_args(argv)
    # Native ggml repacking logs write to fd 1; redirect stdout to stderr so protocol stays pure.
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    recognizer = None
    try:
        try:
            with open("/proc/self/oom_score_adj", "w") as handle:
                handle.write("1000")
        except OSError:
            pass
        gguf_path = Path(args.model_dir) / MODEL_FILE
        recognizer = CrispCohereRecognizer(gguf_path, threads=args.threads)
        try:
            fd = os.open(gguf_path, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)
        except (OSError, AttributeError):
            pass
        ready = {
            "type": "ready",
            "engine": args.engine,
            "languages": list(COHERE_LANGUAGES),
            "chunkMs": 1000,
            "rssMiB": rss_mib(),
        }
        out.write(json.dumps(ready) + "\n")
        out.flush()
    except Exception as error:
        if recognizer is not None:
            recognizer.close()
        out.write(json.dumps({"type": "error", "message": type(error).__name__}) + "\n")
        out.flush()
        return 1
    try:
        return serve(sys.stdin, out, recognizer, Options(args.engine, args.max_streams))
    finally:
        recognizer.close()


if __name__ == "__main__":
    sys.exit(main())
