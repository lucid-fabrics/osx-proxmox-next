"""The hybrid CPU rule: Python detector, bash twin (arm64/lib/hybridcpu.sh), planner, doctor and CLI."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from arm64_fakes import REF, SHA
from hybrid_fixtures import CASES, freq, make_sysfs
from osx_proxmox_next import hybrid_cpu
from osx_proxmox_next.arm64 import Arm64Config, validate_arm64_config
from osx_proxmox_next.arm64_planner import build_arm64_plan, runner_cpu
from osx_proxmox_next.doctor import Severity, run_doctor
from osx_proxmox_next.hybrid_cpu import detect_fast_cpus, format_cpu_list, parse_cpu_list, runner_cpu_fix
from osx_proxmox_next.infrastructure import CommandResult, ProxmoxAdapter

BASH_LIB = Path(__file__).resolve().parent.parent / "arm64" / "lib" / "hybridcpu.sh"


def bash_detect(root: Path) -> str:
    out = subprocess.run(["bash", str(BASH_LIB), str(root)], capture_output=True, text=True, check=True, timeout=30)
    return out.stdout.strip()


@pytest.mark.parametrize("name", sorted(CASES))
def test_python_detector_matches_the_expected_fast_set(name, tmp_path):
    kwargs, want = CASES[name]
    assert format_cpu_list(detect_fast_cpus(make_sysfs(tmp_path, **kwargs))) == want


@pytest.mark.parametrize("name", sorted(CASES))
def test_bash_detector_gives_the_same_answer(name, tmp_path):
    kwargs, want = CASES[name]
    assert bash_detect(make_sysfs(tmp_path, **kwargs)) == want


def test_a_root_without_sysfs_is_homogeneous_in_both(tmp_path):
    assert detect_fast_cpus(tmp_path / "nothing") == [] and bash_detect(tmp_path / "nothing") == ""


def test_the_default_root_is_the_module_setting(tmp_path, monkeypatch):
    make_sysfs(tmp_path, **CASES["intel-13980hx"][0])
    monkeypatch.setattr(hybrid_cpu, "SYSFS_ROOT", tmp_path)
    assert format_cpu_list(detect_fast_cpus()) == "0-15"


def test_an_unreadable_cpu_dir_is_homogeneous(tmp_path):
    (tmp_path / "devices/system").mkdir(parents=True)
    (tmp_path / "devices/system/cpu").write_text("not a directory")
    assert detect_fast_cpus(tmp_path) == []


def test_cpu_lists_round_trip():
    assert parse_cpu_list("0-3,8, 10-11\n") == [0, 1, 2, 3, 8, 10, 11]
    assert parse_cpu_list("") == [] and parse_cpu_list("3-1") == [] and parse_cpu_list("1,x") == [] and parse_cpu_list("0-99999") == []
    assert parse_cpu_list("1,,2") == [1, 2]
    assert format_cpu_list([8, 0, 1, 2, 3, 3]) == "0-3,8" and format_cpu_list([5]) == "5" and format_cpu_list([]) == ""


# ---- planner

def cfg(**kw) -> Arm64Config:
    base = dict(vmid=478, name="macos27-runner", storage="sn850x", source_ref=REF, source_sha256=SHA)
    base.update(kw)
    return Arm64Config(**base)


@pytest.fixture
def hybrid_host(tmp_path, monkeypatch):
    root = make_sysfs(tmp_path / "hybrid", **CASES["intel-13980hx"][0])
    monkeypatch.setattr(hybrid_cpu, "SYSFS_ROOT", root)
    return root


def create_args(steps):
    return next(s for s in steps if s.title == "Create the runner VM").argv


def test_a_homogeneous_host_plan_is_unchanged():
    steps = build_arm64_plan(cfg())
    assert not any("--affinity" in s.argv for s in steps)
    assert create_args(steps)[create_args(steps).index("--cores") + 1] == "10"
    assert runner_cpu(cfg()) == (10, "", "")


def test_a_hybrid_host_pins_the_runner_and_says_why_in_one_line(hybrid_host):
    steps = build_arm64_plan(cfg())
    pin = next(s for s in steps if "--affinity" in s.argv)
    assert pin.argv == ["qm", "set", "478", "--affinity", "0-15"]
    assert "16 fast threads (0-15)" in pin.title and "\n" not in pin.title and "--no-hybrid-pin" in pin.title
    assert [s.title for s in steps].index(pin.title) == [s.title for s in steps].index("Create the runner VM") + 1


def test_the_default_cores_never_exceed_the_fast_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(hybrid_cpu, "SYSFS_ROOT", make_sysfs(tmp_path, online="0-11", cpus=12, core="0-5", atom="6-11"))
    assert runner_cpu(cfg(cores=10))[:2] == (6, "0-5")


def test_cores_the_user_chose_win_on_a_hybrid_host(hybrid_host):
    assert runner_cpu(cfg(cores=24, cores_set=True))[:2] == (24, "0-15")
    assert runner_cpu(cfg(cores=20))[:2] == (16, "0-15")


def test_a_user_affinity_wins_and_is_passed_through(hybrid_host):
    steps = build_arm64_plan(cfg(affinity="0-7"))
    assert next(s for s in steps if "--affinity" in s.argv).argv[-1] == "0-7"
    assert runner_cpu(cfg(affinity="0-7")) == (10, "0-7", "")


def test_a_user_affinity_is_passed_on_a_homogeneous_host_too():
    steps = build_arm64_plan(cfg(affinity="2-9"))
    assert next(s for s in steps if "--affinity" in s.argv).title == "Pin the runner to the CPUs you chose"


def test_the_opt_out_changes_nothing_on_a_hybrid_host(hybrid_host):
    steps = build_arm64_plan(cfg(hybrid_pin=False))
    assert not any("--affinity" in s.argv for s in steps)
    assert runner_cpu(cfg(hybrid_pin=False)) == (10, "", "")


def test_a_bad_affinity_is_refused():
    assert any("affinity" in i for i in validate_arm64_config(cfg(affinity="0-15; reboot")))
    assert not any("affinity" in i for i in validate_arm64_config(cfg(affinity="0-7,16,20-23")))


# ---- CLI and wizard

def run_cli(argv, capsys):
    from osx_proxmox_next import cli
    rc = cli.run_cli(["arm64", "plan", "--json", "--vmid", "478", "--name", "macos27-runner", "--storage", "sn850x",
                      "--source-ref", REF, "--source-sha256", SHA, *argv])
    assert rc == 0
    import json
    return json.loads(capsys.readouterr().out)


def test_cli_cores_default_is_capped_but_an_explicit_value_is_kept(hybrid_host, capsys):
    plan = run_cli([], capsys)
    create = next(s for s in plan if s["title"] == "Create the runner VM")["argv"]
    assert create[create.index("--cores") + 1] == "10" and any("--affinity" in s["argv"] for s in plan)
    plan = run_cli(["--cores", "24"], capsys)
    create = next(s for s in plan if s["title"] == "Create the runner VM")["argv"]
    assert create[create.index("--cores") + 1] == "24"


def test_cli_flags_set_affinity_and_opt_out(hybrid_host, capsys):
    assert next(s for s in run_cli(["--affinity", "0-7"], capsys) if "--affinity" in s["argv"])["argv"][-1] == "0-7"
    assert not any("--affinity" in s["argv"] for s in run_cli(["--no-hybrid-pin"], capsys))


def test_the_wizard_marks_custom_cores_as_chosen():
    from osx_proxmox_next.models import wizard_state as ws
    state = ws.NewMacState(macos=ws.ARM64_KEY, size="custom", custom_cores="12", custom_memory_gb="12", custom_disk_gb="120",
                           vmid="478", name="macos27-runner", storage="local-lvm")
    errors, config = ws.validate_arm64_new_mac(state, {})
    assert not errors and config.cores_set and config.cores == 12


# ---- doctor

class FakeAdapter(ProxmoxAdapter):
    def __init__(self, text: str):
        self.text = text

    def qm(self, *args):
        return CommandResult(ok=True, returncode=0, output=self.text)


def runner_config(**extra) -> str:
    base = {"tags": "osx-next-arm64", "cores": "24", "name": "macos27-runner", **extra}
    return "\n".join(f"{k}: {v}" for k, v in base.items())


def test_the_runner_doctor_reports_an_unpinned_oversized_runner_and_the_exact_fix(hybrid_host):
    (check,) = run_doctor(310, adapter=FakeAdapter(runner_config()))
    assert check.severity == Severity.WARN
    assert check.fix == "qm set 310 --affinity 0-15 --cores 16"
    assert "not pinned to the fast cores" in check.message and "24 vCPUs for 16 fast threads" in check.message
    assert "Nothing was changed" in check.message


def test_the_runner_doctor_is_quiet_when_pinned_and_sized(hybrid_host):
    (check,) = run_doctor(310, adapter=FakeAdapter(runner_config(affinity="0-15", cores="16")))
    assert check.severity == Severity.OK and "0-15" in check.message


def test_the_runner_doctor_flags_an_affinity_that_reaches_slow_cores(hybrid_host):
    (check,) = run_doctor(310, adapter=FakeAdapter(runner_config(affinity="0-23", cores="10")))
    assert check.severity == Severity.WARN and check.fix == "qm set 310 --affinity 0-15"
    assert "slow cores" in check.message


def test_the_runner_doctor_on_a_homogeneous_host_is_ok():
    (check,) = run_doctor(310, adapter=FakeAdapter(runner_config()))
    assert check.severity == Severity.OK and "no pinning" in check.message


def test_a_non_numeric_cores_value_is_not_reported():
    assert runner_cpu_fix({"cores": "x", "affinity": "0-3"}, 1, [0, 1, 2, 3]) == ("", "")
    assert runner_cpu_fix({"affinity": "0-3"}, 1, [0, 1, 2, 3]) == ("", "")


def test_the_tag_is_found_among_several():
    from osx_proxmox_next.doctor import _is_arm64_runner
    assert _is_arm64_runner({"tags": "lab;osx-next-arm64"}) and not _is_arm64_runner({"tags": "osx-next"}) and not _is_arm64_runner({})


# ---- bash helpers snapintosh and boot.sh use

def bash_call(call: str, tmp_path: Path, allowed: str | None = "0-31", **env) -> str:
    """Run a hybridcpu.sh function with a fake taskset on PATH and a fake /proc/self/status."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "taskset").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "taskset").chmod(0o755)
    status = tmp_path / "status"
    status.write_text("Name:\tx\n" + (f"Cpus_allowed_list:\t{allowed}\n" if allowed else ""))
    full = {"PATH": f"{bindir}:/usr/bin:/bin", "SNAPINTOSH_PROC_STATUS": str(status), **env}
    out = subprocess.run(["bash", "-c", f'. "{BASH_LIB}"; {call}'], capture_output=True, text=True, env=full, timeout=30, check=True)
    return out.stdout.strip()


def test_the_pin_follows_the_detected_fast_set(tmp_path):
    root = make_sysfs(tmp_path / "s", **CASES["intel-13980hx"][0])
    assert bash_call("hybrid_pin_cpus", tmp_path, SNAPINTOSH_SYSFS=str(root)) == "0-15"
    assert bash_call("hybrid_threads 8", tmp_path, SNAPINTOSH_SYSFS=str(root)) == "16"


def test_the_pin_never_widens_what_the_process_may_use(tmp_path):
    root = make_sysfs(tmp_path / "s", **CASES["intel-13980hx"][0])
    assert bash_call("hybrid_pin_cpus", tmp_path, allowed="2-9", SNAPINTOSH_SYSFS=str(root)) == "2-9"
    assert bash_call("hybrid_pin_cpus", tmp_path, allowed="0-2", SNAPINTOSH_SYSFS=str(root)) == ""
    assert bash_call("hybrid_pin_cpus", tmp_path, allowed="16-31", SNAPINTOSH_SYSFS=str(root)) == ""
    assert bash_call("hybrid_pin_cpus", tmp_path, allowed=None, SNAPINTOSH_SYSFS=str(root)) == "0-15"


def test_a_homogeneous_host_or_the_opt_out_pins_nothing(tmp_path):
    flat = make_sysfs(tmp_path / "a", **CASES["amd-9950x-preferred-core"][0])
    assert bash_call("hybrid_pin_cpus", tmp_path, SNAPINTOSH_SYSFS=str(flat)) == ""
    assert bash_call("hybrid_threads 8", tmp_path, SNAPINTOSH_SYSFS=str(flat)) == bash_call("nproc 2>/dev/null || echo 8", tmp_path)
    hybrid = make_sysfs(tmp_path / "b", **CASES["intel-13980hx"][0])
    assert bash_call("hybrid_pin_cpus", tmp_path, SNAPINTOSH_SYSFS=str(hybrid), SNAPINTOSH_HYBRID="0") == ""


def test_the_fast_list_can_be_given_by_hand(tmp_path):
    assert bash_call("hybrid_pin_cpus", tmp_path, SNAPINTOSH_FAST_CPUS="0-7,16") == "0-7,16"
    assert bash_call("hybrid_pin_cpus", tmp_path, SNAPINTOSH_FAST_CPUS="") == ""


def test_no_taskset_means_no_pin(tmp_path):
    root = make_sysfs(tmp_path / "s", **CASES["intel-13980hx"][0])
    env = {"PATH": "/nonexistent", "SNAPINTOSH_SYSFS": str(root)}
    out = subprocess.run(["/bin/bash", "-c", f'. "{BASH_LIB}"; hybrid_pin_cpus'], capture_output=True, text=True, env=env, timeout=30)
    assert out.stdout == ""


def test_the_doctor_counts_sockets_and_a_reversed_affinity_is_refused():
    assert runner_cpu_fix({"cores": "8", "sockets": "2", "affinity": "0-7"}, 5, list(range(8))) == (
        "has 16 vCPUs for 8 fast threads", "qm set 5 --cores 8 --sockets 1")
    assert runner_cpu_fix({"cores": "6", "affinity": "0-7,16"}, 5, list(range(8)) + [16]) == ("", "")
    assert any("affinity" in i for i in validate_arm64_config(cfg(affinity="9-3")))


def test_a_mistyped_fast_list_pins_nothing_and_the_floor_matches(tmp_path):
    from osx_proxmox_next.arm64 import MIN_CORES
    assert bash_call("hybrid_pin_cpus", tmp_path, allowed=None, SNAPINTOSH_FAST_CPUS="zz") == ""
    assert hybrid_cpu.MIN_FAST >= MIN_CORES
