"""Whether this host can run an engine, with a reason an administrator can act on.

Every threshold comes from the catalog, so the settings form and the runtime never
disagree. Every engine, Whistle included, is unavailable when the CPU budget is under its
minimum (D-930): the reason carries the command that fixes it, when the host has the CPUs.
"""

import asyncio
import math
import platform
import shutil
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from . import __version__, catalog, resources
from .model_store import ModelState

ReasonCode = Literal[
    "memory_limit",
    "host_memory",
    "cpu_quota",
    "cpu_instructions",
    "disk_space",
    "network",
    "storage",
    "architecture",
    "budget",
]
NetworkStatus = Literal["reachable", "unreachable", "unknown"]
ARCHITECTURES = ("x86_64", "aarch64")
GIB = 1024**3
MIB = catalog.MIB


@dataclass(frozen=True)
class Reason:
    code: ReasonCode
    message: str
    measured: float | int | str | None = None
    required: float | int | str | None = None
    fix: dict | None = None  # resources.cpu_fix: what to run so the engine fits


@dataclass(frozen=True)
class Eligibility:
    engine: str
    eligible: bool
    reasons: tuple[Reason, ...]
    advisory: bool = False  # reasons shown but selection allowed (installation advice)


@dataclass(frozen=True)
class HostFacts:
    cpu_quota: float | None
    affinity_cpus: int
    effective_cpus: float
    memory_limit_bytes: int | None
    swap_limit_bytes: int | None
    host_memory_bytes: int | None
    free_disk_bytes: int | None  # on the model store root; None if storage is unavailable
    arch: str
    cpu_flags: frozenset[str]  # empty when /proc/cpuinfo is unreadable
    network: dict[str, NetworkStatus]
    snapshot: dict | None = None  # the resources.snapshot() the facts came from


_flags: dict[Path, frozenset[str]] = {}


# Reason codes that are installation advice (Decision 5), never a reason to refuse an engine.
ADVICE_CODES = frozenset({"host_memory", "budget"})


def cpu_flags(cpuinfo=Path("/proc/cpuinfo")) -> frozenset[str]:
    if cpuinfo not in _flags:
        flags: frozenset[str] = frozenset()
        try:
            for line in cpuinfo.read_text().splitlines():
                key, _, value = line.partition(":")
                if key.strip() in ("flags", "Features"):
                    flags = frozenset(value.split())
                    break
        except OSError:
            pass
        _flags[cpuinfo] = flags
    return _flags[cpuinfo]


def free_disk(root: Path | None, disk_usage=shutil.disk_usage) -> int | None:
    """Free bytes where the models would go; the directory may not exist yet."""
    if root is None:
        return None
    for path in (Path(root), *Path(root).parents):
        if path.exists():
            try:
                return disk_usage(path).free
            except OSError:
                return None
    return None


def host_facts(
    *,
    reader=resources.snapshot,
    store_root: Path | None,
    probe: "NetworkProbe | None" = None,
    cpuinfo=Path("/proc/cpuinfo"),
    disk_usage=shutil.disk_usage,
    arch: str | None = None,
) -> HostFacts:
    data = reader()
    return HostFacts(
        cpu_quota=data.get("cpuQuotaCpus"),
        affinity_cpus=data.get("affinityCpus") or 1,
        effective_cpus=data.get("effectiveCpus") or 1.0,
        memory_limit_bytes=data.get("memoryLimitBytes"),
        swap_limit_bytes=data.get("swapLimitBytes"),
        host_memory_bytes=data.get("hostMemoryBytes"),
        free_disk_bytes=free_disk(store_root, disk_usage),
        arch=arch or platform.machine(),
        cpu_flags=cpu_flags(cpuinfo),
        network={
            engine_id: probe.status(engine_id) if probe else "unknown"
            for engine_id, engine in catalog.ENGINES.items()
            if engine.asset is not None
        },
        snapshot=data,
    )


def _gib(value: float, up: bool = False) -> str:
    """One decimal; a requirement rounds up so that the shown value is always enough."""
    return f"{math.ceil(value / GIB * 10 - 1e-9) / 10:.1f}" if up else f"{value / GIB:.1f}"


def _cpus(value: float) -> str:
    return f"{value:g} CPU" + ("" if value == 1 else "s")


def _cpu_reason(fit: resources.CpuFit) -> Reason | None:
    if fit.fits:
        return None
    return Reason("cpu_quota", resources.cpu_refusal(fit) + ".", fix=resources.cpu_fix(fit))


def assess(engine: catalog.Engine, facts: HostFacts, model: ModelState) -> Eligibility:
    fit = resources.cpu_fit(facts.cpu_quota, facts.affinity_cpus, engine.id)
    if engine.kind == "worker_pool":
        return _assess_whistle(engine, facts, fit)
    needs = engine.requirements
    floor = needs.min_memory_mib * MIB
    reasons = []

    def fail(code, message, measured=None, required=None):
        reasons.append(Reason(code, message, measured, required))

    quota, memory, host = facts.cpu_quota, facts.memory_limit_bytes, facts.host_memory_bytes
    memory_budget = memory or resources.default_memory_budget(engine.id, host)
    advisories = []
    if not quota or not memory or facts.swap_limit_bytes != 0:
        # Advice since D-930: a default budget stands in for a missing limit; the kernel's
        # own limits are the stronger protection, so the command that sets them is shown
        # once the engine fits (until then the CPU reason carries the fix).
        text = (
            f"Container limits are not fully enforced; captions run on a budget of "
            f"{_cpus(fit.budget)} and {_gib(memory_budget)} GiB."
        )
        if fit.fits:
            command = resources.limits_command(engine.id, quota or fit.budget)
            text += f" Kernel limits are stronger: {command}."
        advisories.append(Reason("budget", text))
    if memory_budget < floor:
        fail(
            "memory_limit",
            f"The container memory {'limit' if memory else 'budget'} is "
            f"{_gib(memory_budget)} GiB. {engine.name} needs at least "
            f"{_gib(floor, up=True)} GiB "
            f"({_gib(needs.recommended_memory_mib * MIB)} GiB recommended).",
            memory_budget,
            floor,
        )
    host_needed = 2 * max(memory_budget, floor)
    if not host or host < host_needed:
        # Advice since 0.8.0 (Decision 5): the container's own limit protects the host.
        advisories.append(
            Reason(
                "host_memory",
                (
                    f"The host has {_gib(host)} GiB of RAM. "
                    if host
                    else "The host memory cannot be read. "
                )
                + f"{engine.name} runs best with at least {_gib(host_needed, up=True)} GiB, "
                "twice the container limit.",
                host,
                host_needed,
            )
        )
    if cpu := _cpu_reason(fit):
        reasons.append(cpu)
    if facts.arch not in ARCHITECTURES:
        fail("architecture", "This processor architecture is not supported.", facts.arch)
    elif facts.arch == "x86_64" and facts.cpu_flags:
        missing = [flag for flag in needs.cpu_flags if flag not in facts.cpu_flags]
        if missing:
            fail(
                "cpu_instructions",
                f"This CPU lacks {', '.join(f.upper() for f in missing)}, so {engine.name} "
                "would not keep up in real time.",
                None,
                ",".join(needs.cpu_flags),
            )
    if model.state not in ("ready", "bundled"):
        need = catalog.asset_disk_bytes(engine.asset, model.partial_bytes)
        if facts.free_disk_bytes is None:
            fail(
                "storage",
                "Persistent app storage is unavailable, so the model cannot be downloaded.",
            )
        elif facts.free_disk_bytes < need:
            fail(
                "disk_space",
                f"Downloading needs {_gib(need)} GiB of free space; "
                f"{_gib(facts.free_disk_bytes)} GiB is free.",
                facts.free_disk_bytes,
                need,
            )
        if facts.network.get(engine.id) == "unreachable":
            host_name = urlsplit(engine.asset.url).hostname or "the download server"
            fail("network", f"Cannot reach {host_name} to download the model.")
    if reasons:
        return Eligibility(engine.id, False, tuple(reasons + advisories))
    return Eligibility(engine.id, True, tuple(advisories), advisory=bool(advisories))


def _assess_whistle(engine: catalog.Engine, facts: HostFacts, fit: resources.CpuFit) -> Eligibility:
    data = facts.snapshot
    advice = resources.advice(data, engine.id) if data is not None else []
    if cpu := _cpu_reason(fit):
        notes = tuple(Reason("budget", note + ".") for note in advice)
        return Eligibility(engine.id, False, (cpu, *notes))
    if data is None:
        return Eligibility(engine.id, True, ())
    workers = catalog.worker_ceiling(engine.id, facts.effective_cpus)
    problems = [resources.static_problem(data, workers, engine.id), *advice]
    reasons = tuple(Reason("budget", problem + ".") for problem in problems if problem)
    return Eligibility(engine.id, True, reasons, advisory=bool(reasons))


class NetworkProbe:
    """HEAD the asset URL (redirects followed), 5 s timeout, results cached for 10 minutes."""

    def __init__(
        self,
        opener=urllib.request.urlopen,
        clock=time.monotonic,
        ttl=600,
        *,
        engines=catalog.ENGINES,
        timeout=5.0,
    ):
        self.opener, self.clock, self.ttl = opener, clock, ttl
        self.engines, self.timeout = engines, timeout
        self._results: dict[str, tuple[float, NetworkStatus]] = {}
        self._lock = asyncio.Lock()

    def status(self, engine_id: str) -> NetworkStatus:
        checked = self._results.get(engine_id)
        if checked is None or self.clock() - checked[0] > self.ttl:
            return "unknown"
        return checked[1]

    async def refresh(self, engine_ids: Iterable[str]) -> None:
        async with self._lock:
            for engine_id in engine_ids:
                engine = self.engines.get(engine_id)
                if engine is None or engine.asset is None or self.status(engine_id) != "unknown":
                    continue
                result = await asyncio.to_thread(self._probe, engine.asset.url)
                self._results[engine_id] = (self.clock(), result)

    def _probe(self, url: str) -> NetworkStatus:
        request = urllib.request.Request(
            url, method="HEAD", headers={"User-Agent": f"cassini-live/{__version__}"}
        )
        try:
            with self.opener(request, timeout=self.timeout):
                return "reachable"
        except (urllib.error.URLError, OSError, ValueError):
            return "unreachable"
