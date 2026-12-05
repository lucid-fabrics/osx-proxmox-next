"""Detect a hybrid CPU (fast and slow cores) from sysfs, so the arm64 runner can be pinned to the fast ones.

Emulated vCPUs wait on each other all the time (TLB shootdowns, barriers, locks), so one vCPU thread on a slow
core drags the whole guest. The rule, mirrored in bash by arm64/lib/hybridcpu.sh (both run against the same fixtures):

1. Intel hybrid: /sys/devices/cpu_core/cpus and /sys/devices/cpu_atom/cpus both exist: the fast set is cpu_core.
2. Otherwise a per-CPU speed splits the online CPUs: cpu_capacity, or cpufreq/cpuinfo_max_freq when some online CPU has no
   capacity. The speeds are sorted and cut at the widest gap. The cut counts only when the faster side's slowest CPU
   is at least HYBRID_GAP times the slower side's fastest. AMD's "preferred core" ranking on a homogeneous chip
   spreads max frequency by roughly 10 % (a few hundred MHz between the best and the worst core of a 9950X), so 1.25
   never fires there, while real splits are far apart: Zen 5 against Zen 5c about 1.5, Arm big against LITTLE 1.5 to 2.
3. Anything else is homogeneous: no fast set, nothing changes.

Only online CPUs count, and a missing or unreadable file means "not hybrid", never an error. A fast set under
MIN_FAST threads is ignored: a guest of one or two vCPUs is worse than a mixed one."""

from __future__ import annotations

from pathlib import Path

__all__ = ["HYBRID_GAP", "MIN_FAST", "SYSFS_ROOT", "detect_fast_cpus", "format_cpu_list", "parse_cpu_list", "runner_cpu_fix"]

HYBRID_GAP = 1.25
MIN_FAST = 4
SYSFS_ROOT = Path("/sys")


def parse_cpu_list(text: str) -> list[int]:
    """'0-3,8,10-11' -> [0, 1, 2, 3, 8, 10, 11]; anything malformed -> []."""
    found: set[int] = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        lo, sep, hi = part.partition("-")
        if not (lo.isascii() and lo.isdigit() and (not sep or (hi.isascii() and hi.isdigit()))):
            return []
        first, last = int(lo), int(hi or lo)
        if last < first or last > 65535:
            return []
        found.update(range(first, last + 1))
    return sorted(found)


def format_cpu_list(cpus: list[int]) -> str:
    """[0, 1, 2, 3, 8] -> '0-3,8'."""
    out: list[str] = []
    i = 0
    items = sorted(set(cpus))
    while i < len(items):
        j = i
        while j + 1 < len(items) and items[j + 1] == items[j] + 1:
            j += 1
        out.append(str(items[i]) if i == j else f"{items[i]}-{items[j]}")
        i = j + 1
    return ",".join(out)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return ""


def _online(root: Path) -> list[int]:
    cpu_dir = root / "devices/system/cpu"
    listed = parse_cpu_list(_read(cpu_dir / "online"))
    if listed:
        return listed
    try:
        names = [p.name for p in cpu_dir.iterdir()]
    except OSError:
        return []
    return sorted(int(n[3:]) for n in names if n.startswith("cpu") and n[3:].isascii() and n[3:].isdigit())


def _speeds(root: Path, online: list[int], leaf: str) -> dict[int, int] | None:
    """One number per online CPU from `leaf`, or None unless every online CPU has a positive one."""
    out: dict[int, int] = {}
    for cpu in online:
        text = _read(root / f"devices/system/cpu/cpu{cpu}/{leaf}")
        if not (text.isascii() and text.isdigit()) or int(text) <= 0:
            return None
        out[cpu] = int(text)
    return out


def _split(speeds: dict[int, int]) -> list[int]:
    values = sorted(set(speeds.values()))
    best_at, best_ratio = -1, 0.0
    for i in range(len(values) - 1):
        ratio = values[i + 1] / values[i]
        if ratio > best_ratio:
            best_at, best_ratio = i, ratio
    if best_ratio < HYBRID_GAP:
        return []
    cut = values[best_at + 1]
    return sorted(cpu for cpu, speed in speeds.items() if speed >= cut)


def detect_fast_cpus(root: Path | None = None) -> list[int]:
    """The fast online CPUs of a hybrid host, or [] (homogeneous, too few fast threads, or nothing readable)."""
    root = SYSFS_ROOT if root is None else root
    online = _online(root)
    if not online:
        return []
    core = parse_cpu_list(_read(root / "devices/cpu_core/cpus"))
    atom = parse_cpu_list(_read(root / "devices/cpu_atom/cpus"))
    if core and atom:
        fast = [c for c in core if c in online]
        slow = [c for c in atom if c in online]
        found = fast if fast and slow else []
    else:
        found = []
        for leaf in ("cpu_capacity", "cpufreq/cpuinfo_max_freq"):
            speeds = _speeds(root, online, leaf)
            if speeds:
                found = _split(speeds)
                break
    if len(found) < MIN_FAST or len(found) >= len(online):
        return []
    return found


def runner_cpu_fix(cfg: dict[str, str], vmid: int, fast: list[int]) -> tuple[str, str]:
    """(problem, `qm set` command) for a runner VM config on a hybrid host, or ("", "") when it is fine."""
    fast_list = format_cpu_list(fast)
    allowed = set(parse_cpu_list(cfg.get("affinity", "")))
    problems = []
    args = ""
    if not allowed or not allowed <= set(fast):
        problems.append("is not pinned to the fast cores" if not allowed else "may run on the slow cores")
        args += f" --affinity {fast_list}"
    cores, sockets = cfg.get("cores", ""), cfg.get("sockets", "1")
    total = int(cores) * int(sockets) if cores.isascii() and cores.isdigit() and sockets.isascii() and sockets.isdigit() else 0
    if total > len(fast):
        problems.append(f"has {total} vCPUs for {len(fast)} fast threads")
        args += f" --cores {len(fast)}" + (" --sockets 1" if sockets != "1" else "")
    if not problems:
        return "", ""
    return " and ".join(problems), f"qm set {vmid}{args}"
