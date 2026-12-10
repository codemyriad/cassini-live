"""Bake the pinned CrispASR C++/ggml runtime for Cohere Transcribe 2 into the image.

Only the native shared libraries and third-party notices are extracted; Cassini Live
binds directly to the C ABI via ctypes without CrispASR's Python package.
"""

import ctypes
import fcntl
import hashlib
import json
import os
import platform
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from prepare_assets import BLOCK, download_cache, file_sha256

VERSION = "0.8.57"
RELEASE_URL = f"https://github.com/CrispStrobe/CrispASR/releases/download/v{VERSION}"


@dataclass(frozen=True)
class Archive:
    name: str
    sha256: str
    size: int


ARCHIVES = {
    "x86_64": Archive(
        "crispasr-python-linux-x86_64.tar.gz",
        "86cd4983fafcb89c325d1e455df6293196168f132270e7d627ac378889575fb8",
        12497349,
    ),
    "aarch64": Archive(
        "crispasr-python-linux-arm64.tar.gz",
        "1346084708545975337e819d3d1184fa28c57237f0545cd398262d42c886b942",
        11218785,
    ),
}
KEEP_NAMES = {"LICENSE", "THIRD_PARTY_NOTICES.txt"}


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


def _download(archive: Archive, destination: Path) -> None:
    if destination.is_file() and destination.stat().st_size == archive.size:
        if file_sha256(destination) == archive.sha256:
            return
    if destination.exists():
        destination.unlink()
    headers = {"Accept-Encoding": "identity", "User-Agent": "cassini-live-build/1.0"}
    url = f"{RELEASE_URL}/{archive.name}"
    digest = hashlib.sha256()
    done = 0
    with urlopen(Request(url, headers=headers), timeout=60) as response:
        if response.status != 200:
            raise RuntimeError(f"Unexpected download status for {archive.name}: {response.status}")
        with destination.open("wb") as out:
            while block := response.read(BLOCK):
                done += len(block)
                if done > archive.size:
                    raise RuntimeError(f"Download exceeds pinned size for {archive.name}")
                digest.update(block)
                out.write(block)
    if done != archive.size or digest.hexdigest() != archive.sha256:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Checksum mismatch for {archive.name}")


def _want(basename: str) -> bool:
    return (
        basename in KEEP_NAMES or basename.endswith(".so") or ".so." in basename
    ) and basename != "libcrispasr_helpers.so"


def _smoke_check(target: Path) -> None:
    for dep in (
        "libgomp.so.1",
        "libblas.so.3",
        "libopenblas.so.0",
        "libggml-base.so",
        "libggml-cpu.so",
        "libggml.so",
        "libwhisper.so",
    ):
        path = target / dep
        if path.exists():
            ctypes.CDLL(str(path), mode=ctypes.RTLD_GLOBAL)
    lib = ctypes.CDLL(str(target / "libcrispasr.so"))
    lib.cohere_v2_context_default_params.argtypes = []
    lib.cohere_v2_context_default_params.restype = _CohereV2Params
    params = lib.cohere_v2_context_default_params()
    if params.beam_size < 1:
        raise RuntimeError("Unexpected default parameters from libcrispasr")


def main() -> None:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "models/crispasr")
    target.mkdir(parents=True, exist_ok=True)
    architecture = platform.machine()
    archive = ARCHIVES[architecture]
    cache = download_cache(target)
    cache.mkdir(parents=True, exist_ok=True)
    tarball = cache / archive.name
    with tarball.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _download(archive, tarball)
        if file_sha256(tarball) != archive.sha256:
            tarball.unlink(missing_ok=True)
            raise RuntimeError(f"Cached checksum mismatch for {archive.name}")

        with tempfile.TemporaryDirectory(dir=target) as staging_str:
            staging = Path(staging_str)
            symlinks: list[tuple[str, str]] = []
            files: list[str] = []
            with tarfile.open(tarball, "r:gz") as tar:
                for member in tar.getmembers():
                    basename = Path(member.name).name
                    if not basename or not _want(basename):
                        continue
                    if member.issym():
                        link_target = Path(member.linkname).name
                        if link_target != member.linkname:
                            raise RuntimeError(f"Unexpected symlink target: {member.linkname}")
                        symlinks.append((basename, link_target))
                    elif member.isfile():
                        extracted = tar.extractfile(member)
                        if extracted is None:
                            continue
                        dest = staging / basename
                        dest.write_bytes(extracted.read())
                        os.chmod(dest, 0o755 if ".so" in basename else 0o644)
                        files.append(basename)
            for name in dict.fromkeys(files):
                (staging / name).replace(target / name)
            for name, link_target in dict.fromkeys(symlinks):
                link_path = target / name
                tmp_link = staging / name
                os.symlink(link_target, tmp_link)
                tmp_link.replace(link_path)

    _smoke_check(target)
    manifest = {
        "engine": "crispasr",
        "version": VERSION,
        "architecture": architecture,
        "archive": archive.name,
        "archiveSha256": archive.sha256,
        "sha256": {
            p.name: file_sha256(p)
            for p in sorted(target.iterdir())
            if p.is_file() and not p.is_symlink() and p.name != "manifest.json"
        },
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
