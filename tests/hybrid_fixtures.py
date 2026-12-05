"""sysfs trees for the hybrid CPU rule. The Python detector and arm64/lib/hybridcpu.sh run against the same ones."""
from __future__ import annotations

from pathlib import Path


def make_sysfs(root: Path, *, online: str | None, cpus: int, core: str | None = None, atom: str | None = None,
               capacity: dict[int, int] | None = None, max_freq: dict[int, int] | None = None) -> Path:
    cpu = root / "devices/system/cpu"
    cpu.mkdir(parents=True)
    if online is not None:
        (cpu / "online").write_text(online + "\n")
    for n in range(cpus):
        (cpu / f"cpu{n}").mkdir()
        if capacity and n in capacity:
            (cpu / f"cpu{n}/cpu_capacity").write_text(f"{capacity[n]}\n")
        if max_freq and n in max_freq:
            (cpu / f"cpu{n}/cpufreq").mkdir()
            (cpu / f"cpu{n}/cpufreq/cpuinfo_max_freq").write_text(f"{max_freq[n]}\n")
    for name, value in (("cpu_core", core), ("cpu_atom", atom)):
        if value is not None:
            (root / f"devices/{name}").mkdir(parents=True)
            (root / f"devices/{name}/cpus").write_text(value + "\n")
    return root


def freq(count: int, fast: range, fast_khz: int, slow_khz: int) -> dict[int, int]:
    return {n: fast_khz if n in fast else slow_khz for n in range(count)}


def zen_preferred(count: int) -> dict[int, int]:
    """A 9950X-like ranking: every core's max frequency differs a little (5.75 GHz down to 5.4 GHz)."""
    return {n: 5_752_000 - (n % 16) * 23_000 for n in range(count)}


# name: (builder kwargs, expected fast list as text)
CASES: dict[str, tuple[dict, str]] = {
    "intel-13980hx": (dict(online="0-31", cpus=32, core="0-15", atom="16-31"), "0-15"),
    "intel-non-hybrid": (dict(online="0-15", cpus=16, max_freq=freq(16, range(16), 5_000_000, 5_000_000)), ""),
    "intel-core-only-dirs": (dict(online="0-15", cpus=16, core="0-15"), ""),
    "intel-atoms-offline": (dict(online="0-15", cpus=32, core="0-15", atom="16-31"), ""),
    "intel-p-core-offline": (dict(online="0-1,4-31", cpus=32, core="0-15", atom="16-31"), "0-1,4-15"),
    "intel-two-p-cores": (dict(online="0-9", cpus=10, core="0-1", atom="2-9"), ""),
    "intel-no-online-file": (dict(online=None, cpus=8, core="0-3", atom="4-7"), "0-3"),
    "amd-9950x-preferred-core": (dict(online="0-31", cpus=32, max_freq=zen_preferred(32)), ""),
    "amd-zen5-zen5c": (dict(online="0-23", cpus=24, max_freq=freq(24, range(8), 5_100_000, 3_300_000)), "0-7"),
    "arm-style-capacity": (dict(online="0-7", cpus=8, capacity={**{n: 1024 for n in range(4, 8)}, **{n: 512 for n in range(4)}}), "4-7"),
    "capacity-wins-over-freq": (dict(online="0-7", cpus=8, capacity={n: 1024 if n < 4 else 400 for n in range(8)},
                                      max_freq={n: 3_000_000 for n in range(8)}), "0-3"),
    "zen-split-with-offline-slow-cpu": (dict(online="0-7,9-23", cpus=24, max_freq=freq(24, range(8), 5_100_000, 3_300_000)), "0-7"),
    "gap-exactly-1.25": (dict(online="0-7", cpus=8, capacity={n: 1000 if n < 4 else 800 for n in range(8)}), "0-3"),
    "gap-just-under-1.25": (dict(online="0-7", cpus=8, capacity={n: 1000 if n < 4 else 801 for n in range(8)}), ""),
    "three-tiers-cut-at-widest": (dict(online="0-11", cpus=12,
                                       capacity={**{n: 1024 for n in range(4)}, **{n: 700 for n in range(4, 8)}, **{n: 300 for n in range(8, 12)}}), "0-7"),
    "partial-capacity-falls-to-freq": (dict(online="0-7", cpus=8, capacity={0: 1024, 1: 1024},
                                            max_freq=freq(8, range(4), 4_000_000, 2_000_000)), "0-3"),
    "missing-speed-for-one-cpu": (dict(online="0-7", cpus=8, max_freq={n: 4_000_000 if n < 4 else 2_000_000 for n in range(7)}), ""),
    "no-speed-files": (dict(online="0-7", cpus=8), ""),
    "malformed-online-falls-back-to-dirs": (dict(online="garbage", cpus=8, core="0-3", atom="4-7"), "0-3"),
    "malformed-core-list": (dict(online="0-7", cpus=8, core="x-y", atom="4-7"), ""),
    "zero-capacity": (dict(online="0-7", cpus=8, capacity={n: 0 for n in range(8)}), ""),
}
