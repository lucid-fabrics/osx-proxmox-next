from pathlib import Path
from osx_proxmox_next.defaults import CpuInfo
from osx_proxmox_next.domain import VmConfig
from osx_proxmox_next.planner import (
    build_plan, _cpu_args,
    fetch_vm_info, build_destroy_plan,
    POST_INSTALL_BOOT_ORDER,
)
from osx_proxmox_next.script_renderer import (
    render_script, _plist_patch_script,
    _loop_cleanup_script, _mount_source_oc_script, _format_dest_oc_script,
)
from osx_proxmox_next.infrastructure import CommandResult


def _cpu(vendor="Intel", model_name="", family=6, model=85, needs_emulated=False, xeon_hedt_model=""):
    """Helper to build CpuInfo for tests."""
    return CpuInfo(vendor=vendor, model_name=model_name, family=family,
                   model=model, needs_emulated_cpu=needs_emulated, xeon_hedt_model=xeon_hedt_model)


def _cfg(macos: str) -> VmConfig:
    return VmConfig(
        vmid=901,
        name="macos-test",
        macos=macos,
        cores=8,
        memory_mb=16384,
        disk_gb=128,
        bridge="vmbr0",
        storage="local-lvm",
        installer_path="",
    )


def test_build_plan_rejects_invalid_config() -> None:
    """build_plan must enforce validate_config at the boundary."""
    import pytest
    bad = VmConfig(vmid=5, name="x", macos="invalid", cores=1,
                   memory_mb=100, disk_gb=10, bridge="br0", storage="")
    with pytest.raises(ValueError, match="Invalid VM config"):
        build_plan(bad)


def test_build_plan_includes_core_steps() -> None:
    steps = build_plan(_cfg("sequoia"))
    titles = [step.title for step in steps]
    assert "Validate storage target" in titles
    assert "Create VM shell" in titles
    assert "Apply macOS hardware profile" in titles
    assert "Build OpenCore boot disk" in titles
    assert "Import and attach OpenCore disk" in titles
    assert "Stamp recovery with Apple icon flavour" in titles
    assert "Import and attach macOS recovery" in titles
    assert "Set boot order" in titles
    assert any(step.command.startswith("qm start") for step in steps)


def test_build_plan_storage_validation_is_first_disk_step() -> None:
    steps = build_plan(_cfg("sequoia"))
    titles = [step.title for step in steps]
    validate_idx = titles.index("Validate storage target")
    efi_idx = titles.index("Attach EFI disk")
    assert validate_idx < efi_idx
    validate_step = steps[validate_idx]
    assert "pvesm list" in validate_step.command
    assert "local-lvm" in validate_step.command


def test_build_plan_attaches_no_tpm() -> None:
    steps = build_plan(_cfg("sequoia"))
    assert not any("tpmstate" in step.command for step in steps)


def test_recovery_stamp_stale_cleanup_before_python3() -> None:
    steps = build_plan(_cfg("sonoma"))
    stamp = next(s for s in steps if s.title == "Stamp recovery with Apple icon flavour")
    cmd = stamp.command
    losetup_pos = cmd.index("losetup -j")
    python3_pos = cmd.index("python3 -c")
    assert losetup_pos < python3_pos, "stale loop cleanup must run before python3 HFS+ fix"
    # Ensure RLOOP=$(losetup...) is after python3 (conditional on python3 success)
    rloop_assign_pos = cmd.index("RLOOP=$(losetup")
    assert python3_pos < rloop_assign_pos, "RLOOP must be set after python3 succeeds"


def test_build_plan_tahoe_no_preview_warning() -> None:
    cfg = _cfg("tahoe")
    cfg.installer_path = "/tmp/tahoe.iso"
    steps = build_plan(cfg)
    assert steps[0].title != "Preview warning"


def test_render_script_contains_metadata() -> None:
    cfg = _cfg("sequoia")
    script = render_script(cfg, build_plan(cfg))
    assert "#!/usr/bin/env bash" in script
    assert "macOS Sequoia 15" in script
    assert "qm create 901" in script


def test_build_plan_boot_order_is_shell_safe() -> None:
    steps = build_plan(_cfg("sequoia"))
    boot = next(step for step in steps if step.title == "Set boot order")
    assert "--boot 'order=ide2;virtio0;ide0'" in boot.command


def test_build_plan_sets_applesmc_args() -> None:
    steps = build_plan(_cfg("sequoia"))
    profile = next(step for step in steps if step.title == "Apply macOS hardware profile")
    assert "isa-applesmc" in profile.command
    assert "--vga std" in profile.command


def test_build_plan_includes_smbios_step() -> None:
    import base64
    steps = build_plan(_cfg("sequoia"))
    titles = [step.title for step in steps]
    assert "Set SMBIOS identity" in titles
    smbios_step = next(step for step in steps if step.title == "Set SMBIOS identity")
    assert "--smbios1" in smbios_step.command
    assert "base64=1," in smbios_step.command
    assert f"manufacturer={base64.b64encode(b'Apple Inc.').decode()}" in smbios_step.command
    assert f"family={base64.b64encode(b'Mac').decode()}" in smbios_step.command


def test_build_plan_skips_smbios_when_disabled() -> None:
    cfg = _cfg("sequoia")
    cfg.no_smbios = True
    steps = build_plan(cfg)
    titles = [step.title for step in steps]
    assert "Set SMBIOS identity" not in titles


def test_build_plan_uses_provided_smbios() -> None:
    import base64
    cfg = _cfg("sequoia")
    cfg.smbios_serial = "TESTSERIAL12"
    cfg.smbios_uuid = "12345678-1234-1234-1234-123456789ABC"
    cfg.smbios_model = "MacPro7,1"
    steps = build_plan(cfg)
    smbios_step = next(step for step in steps if step.title == "Set SMBIOS identity")
    assert f"serial={base64.b64encode(b'TESTSERIAL12').decode()}" in smbios_step.command
    assert "12345678-1234-1234-1234-123456789ABC" in smbios_step.command
    assert f"product={base64.b64encode(b'MacPro7,1').decode()}" in smbios_step.command


def test_build_plan_uses_importdisk_for_opencore(monkeypatch) -> None:
    from pathlib import Path
    import osx_proxmox_next.planner as planner

    monkeypatch.setattr(planner, "resolve_opencore_path", lambda _macos, extra_dirs=None: Path("/mnt/pve/wd2tb/template/iso/opencore-tahoe.iso"))
    monkeypatch.setattr(
        planner,
        "resolve_recovery_or_installer_path",
        lambda _cfg, extra_dirs=None: Path("/mnt/pve/wd2tb/template/iso/macos-tahoe-full.iso"),
    )
    cfg = _cfg("tahoe")
    cfg.installer_path = ""
    steps = build_plan(cfg)
    oc = next(step for step in steps if step.title == "Import and attach OpenCore disk")
    assert "qm importdisk" in oc.command
    assert "opencore-tahoe-vm901.img" in oc.command
    assert "/mnt/pve" not in oc.command.split("opencore-tahoe-vm901.img")[0].split()[-1]
    assert "media=disk" in oc.command
    assert "pvesm path" in oc.command
    assert "dd if=" in oc.command
    # RBD paths skip the GPT fix (qemu-img dd would fail "File exists" on
    # an already-imported RBD volume); only non-RBD paths run dd.
    assert "qemu-img dd" not in oc.command
    assert '[[ "$DEV" != rbd:* ]]' in oc.command


def test_build_plan_uses_importdisk_for_recovery(monkeypatch) -> None:
    from pathlib import Path
    import osx_proxmox_next.planner as planner

    monkeypatch.setattr(
        planner,
        "resolve_recovery_or_installer_path",
        lambda _cfg, extra_dirs=None: Path("/var/lib/vz/template/iso/sonoma-recovery.img"),
    )
    cfg = _cfg("sonoma")
    steps = build_plan(cfg)
    recovery = next(step for step in steps if step.title == "Import and attach macOS recovery")
    assert "qm importdisk" in recovery.command
    assert "sonoma-recovery.img" in recovery.command
    assert "media=disk" in recovery.command


def test_build_plan_forwards_iso_dir_to_resolvers(monkeypatch, tmp_path) -> None:
    """A custom iso_dir (e.g. a non-default storage pool) must reach the asset
    resolvers, or plan generation falls back to the default template dir and
    never finds a recovery image downloaded to a custom pool."""
    import osx_proxmox_next.planner as planner

    captured = {}

    def fake_opencore(_macos, extra_dirs=None):
        captured["opencore"] = extra_dirs
        return tmp_path / "opencore-sonoma.iso"

    def fake_recovery(_cfg, extra_dirs=None):
        captured["recovery"] = extra_dirs
        return tmp_path / "sonoma-recovery.img"

    monkeypatch.setattr(planner, "resolve_opencore_path", fake_opencore)
    monkeypatch.setattr(planner, "resolve_recovery_or_installer_path", fake_recovery)

    cfg = _cfg("sonoma")
    cfg.iso_dir = str(tmp_path)
    build_plan(cfg)

    assert captured["opencore"] == [tmp_path]
    assert captured["recovery"] == [tmp_path]


def test_build_plan_no_iso_dir_passes_empty_extra_dirs(monkeypatch, tmp_path) -> None:
    """No iso_dir configured means no extra search roots, matching required_assets."""
    import osx_proxmox_next.planner as planner

    captured = {}
    monkeypatch.setattr(
        planner, "resolve_opencore_path",
        lambda _macos, extra_dirs=None: captured.setdefault("opencore", extra_dirs) or tmp_path / "opencore-sonoma.iso",
    )
    monkeypatch.setattr(
        planner, "resolve_recovery_or_installer_path",
        lambda _cfg, extra_dirs=None: captured.setdefault("recovery", extra_dirs) or tmp_path / "sonoma-recovery.img",
    )

    build_plan(_cfg("sonoma"))

    assert captured["opencore"] == []
    assert captured["recovery"] == []


def test_smbios_model_fallback():
    import base64
    cfg = _cfg("sequoia")
    cfg.smbios_serial = "TESTSERIAL12"
    cfg.smbios_uuid = "12345678-1234-1234-1234-123456789ABC"
    cfg.smbios_model = ""  # empty model triggers fallback
    steps = build_plan(cfg)
    smbios_step = next(step for step in steps if step.title == "Set SMBIOS identity")
    assert f"product={base64.b64encode(b'MacPro7,1').decode()}" in smbios_step.command


def test_build_plan_includes_build_oc_step() -> None:
    steps = build_plan(_cfg("sequoia"))
    titles = [step.title for step in steps]
    assert "Build OpenCore boot disk" in titles
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "losetup" in build.command
    assert "blkid" in build.command
    assert "vfat" in build.command
    assert "SRC_PART" in build.command
    assert "ScanPolicy" in build.command
    assert "DmgLoading" in build.command
    assert "sgdisk" in build.command
    # Verify ordering: build comes before import OC, before recovery
    build_idx = titles.index("Build OpenCore boot disk")
    oc_idx = titles.index("Import and attach OpenCore disk")
    recovery_idx = titles.index("Import and attach macOS recovery")
    assert build_idx < oc_idx < recovery_idx


def test_build_plan_recovery_uses_importdisk(monkeypatch) -> None:
    """Recovery images (.img and .iso) are always imported as disk."""
    from pathlib import Path
    import osx_proxmox_next.planner as planner

    for suffix in (".iso", ".img"):
        monkeypatch.setattr(
            planner,
            "resolve_recovery_or_installer_path",
            lambda _cfg, s=suffix, extra_dirs=None: Path(f"/var/lib/vz/template/iso/sonoma-recovery{s}"),
        )
        cfg = _cfg("sonoma")
        steps = build_plan(cfg)
        titles = [s.title for s in steps]
        assert "Import and attach macOS recovery" in titles
        recovery = next(s for s in steps if s.title == "Import and attach macOS recovery")
        assert "qm importdisk" in recovery.command
        assert "media=disk" in recovery.command


def test_smbios_values_are_base64_encoded():
    """Smbios1 values must be Base64-encoded for Proxmox with base64=1 flag."""
    import base64
    cfg = _cfg("tahoe")
    cfg.installer_path = "/tmp/tahoe.iso"
    cfg.smbios_serial = "TESTSERIAL12"
    cfg.smbios_uuid = "12345678-1234-1234-1234-123456789ABC"
    cfg.smbios_model = "MacPro7,1"
    steps = build_plan(cfg)
    smbios_step = next(step for step in steps if step.title == "Set SMBIOS identity")
    encoded = base64.b64encode(b"MacPro7,1").decode()
    assert "base64=1," in smbios_step.command
    assert f"product={encoded}," in smbios_step.command
    assert "MacPro7,1" not in smbios_step.command


def test_render_script_simple() -> None:
    cfg = _cfg("sequoia")
    script = render_script(cfg, build_plan(cfg))
    assert "#!/usr/bin/env bash" in script
    assert "qm create 901" in script
    assert "Build OpenCore boot disk" in script


# ── CPU Detection Tests ───────────────────────────────────────────────


def test_cpu_args_intel() -> None:
    """Legacy Intel → -cpu host passthrough without KVM paravirt flags (macOS doesn't use them)."""
    cpu = _cpu(vendor="Intel", needs_emulated=False)
    args = _cpu_args(cpu)
    assert "-cpu host," in args
    assert "vendor=GenuineIntel" in args
    assert "kvm_pv_unhalt" not in args
    assert "kvm_pv_eoi" not in args
    assert "vmware-cpuid-freq=on" in args


def test_cpu_args_amd() -> None:
    """AMD → Cascadelake-Server emulation."""
    cpu = _cpu(vendor="AMD", needs_emulated=True)
    args = _cpu_args(cpu)
    assert "Cascadelake-Server" in args
    assert "vendor=GenuineIntel" in args
    assert "vmware-cpuid-freq=on" in args
    assert "-avx512f" in args
    assert "-pcid" in args
    assert "host" not in args


def test_cpu_args_intel_hybrid() -> None:
    """Hybrid Intel (12th gen+) → Cascadelake-Server, same as AMD."""
    cpu = _cpu(vendor="Intel", model=151, needs_emulated=True)
    args = _cpu_args(cpu)
    assert "Cascadelake-Server" in args
    assert "-avx512f" in args
    assert "-pcid" in args
    assert "host" not in args


def test_cpu_args_xeon_hedt() -> None:
    """Real HEDT Xeon (E5/E7 v2-v4) gets the fixed emulated model, not -cpu host."""
    cpu = _cpu(vendor="Intel", needs_emulated=False, xeon_hedt_model="Broadwell-noTSX,model=158")
    args = _cpu_args(cpu)
    assert "-cpu Broadwell-noTSX,model=158," in args
    assert "vendor=GenuineIntel" in args
    assert "vmware-cpuid-freq=on" in args
    assert "-cpu host" not in args


def test_cpu_args_override() -> None:
    """CLI --cpu-model override takes precedence."""
    cpu = _cpu(vendor="Intel", needs_emulated=False)
    args = _cpu_args(cpu, override="Skylake-Server-IBRS")
    assert "Skylake-Server-IBRS" in args
    assert "kvm=on" in args
    assert "vendor=GenuineIntel" in args
    assert "Cascadelake" not in args
    assert "host" not in args


def test_cpu_args_penryn_adds_the_instructions_macos_needs() -> None:
    """Bare Penryn hangs recovery on the Apple logo at 0% (issue #142, live
    repro): the model predates SSE4.2, POPCNT and AVX/AVX2."""
    cpu = _cpu(vendor="Intel", needs_emulated=False)
    args = _cpu_args(cpu, override="Penryn")
    assert args.startswith("-cpu Penryn,")
    for flag in ("+sse4.2", "+popcnt", "+avx", "+avx2", "+fma", "+bmi2", "+xsave"):
        assert f"{flag}," in args + ","
    assert args.endswith(",check")  # warn, never refuse, when the host lacks one


def test_cpu_args_other_overrides_get_no_penryn_features() -> None:
    cpu = _cpu(vendor="Intel", needs_emulated=False)
    assert "+avx2" not in _cpu_args(cpu, override="Skylake-Server-IBRS")


def test_build_plan_amd_uses_cascadelake(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="AMD", needs_emulated=True))
    steps = build_plan(_cfg("sequoia"))
    profile = next(step for step in steps if step.title == "Apply macOS hardware profile")
    assert "Cascadelake-Server" in profile.command
    assert "vendor=GenuineIntel" in profile.command


def test_build_plan_intel_uses_host(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    profile = next(step for step in steps if step.title == "Apply macOS hardware profile")
    assert "-cpu host," in profile.command
    assert "vendor=GenuineIntel" in profile.command


def test_build_plan_intel_hybrid_uses_cascadelake(monkeypatch) -> None:
    """Hybrid Intel gets Cascadelake-Server but NOT AMD kernel patches."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", model=151, needs_emulated=True))
    steps = build_plan(_cfg("sequoia"))
    profile = next(step for step in steps if step.title == "Apply macOS hardware profile")
    assert "Cascadelake-Server" in profile.command
    # Must NOT have AMD kernel patches
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "AppleCpuPmCfgLock" not in build.command
    assert "AppleXcpmCfgLock" not in build.command


def test_build_plan_amd_config(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="AMD", needs_emulated=True))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    # Power management locks flipped for AMD
    assert "AppleCpuPmCfgLock" in build.command
    assert "AppleXcpmCfgLock" in build.command
    # SecureBootModel=Disabled so shipped PENRYN patches apply
    assert 'SecureBootModel\"]=\"Disabled\"' in build.command
    # No full AMD_Vanilla patches (Cascadelake-Server handles CPUID)
    assert "cpuid_cores_per_package" not in build.command


def test_build_plan_default_no_verbose(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    steps = build_plan(cfg)
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "revblock=pci -v" not in build.command  # -v only with --verbose-boot
    assert "keepsyms=1 debug=0x100 revblock=pci" in build.command


def test_build_plan_verbose_boot(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.verbose_boot = True
    steps = build_plan(cfg)
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "keepsyms=1 debug=0x100 revblock=pci -v" in build.command


def test_build_plan_intel_no_amd_config(monkeypatch) -> None:
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "AppleCpuPmCfgLock" not in build.command


def test_build_plan_oc_disk_hides_opencore_entry(monkeypatch) -> None:
    """OC ESP must have .contentVisibility=Auxiliary to hide from picker."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert ".contentVisibility" in build.command
    assert "Auxiliary" in build.command
    assert "HideAuxiliary" in build.command


def test_build_plan_stamps_recovery_flavour(monkeypatch) -> None:
    """Recovery must be stamped with custom name and volume icon."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    stamp = next(step for step in steps if step.title == "Stamp recovery with Apple icon flavour")
    assert ".contentDetails" in stamp.command
    assert "InstallAssistant.icns" in stamp.command
    assert ".VolumeIcon.icns" in stamp.command
    assert "hfsplus" in stamp.command
    # Stamp must come before import
    titles = [s.title for s in steps]
    assert titles.index("Stamp recovery with Apple icon flavour") < titles.index("Import and attach macOS recovery")


def test_stamp_step_guards_missing_recovery(monkeypatch) -> None:
    """A missing recovery image must fail with a clear message, not a losetup cascade."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    stamp = next(step for step in steps if step.title == "Stamp recovery with Apple icon flavour")
    assert "ERROR: Recovery image not found" in stamp.command
    assert "osx-next-cli download --macos sequoia" in stamp.command


def test_stamp_step_aligns_recovery_before_import(monkeypatch) -> None:
    """Apply must pad the recovery image to a 1MiB boundary.

    Download-time alignment only covers fresh builds; an image cached by an
    older version (or built by hand) reaches apply unaligned and QEMU then
    refuses to start with "Image size is not a multiple of request alignment".
    """
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    stamp = next(step for step in steps if step.title == "Stamp recovery with Apple icon flavour")
    assert "stat -c%s" in stamp.command
    assert "(SZ + 1048575) / 1048576 * 1048576" in stamp.command
    assert "truncate -s" in stamp.command
    # Alignment must happen before the HFS+ flag fix touches the image
    assert stamp.command.index("truncate -s") < stamp.command.index("HFS+ flags fixed")


def test_stamp_step_drops_a_leading_esp_before_touching_partition_1(monkeypatch) -> None:
    """Monterey's BaseSystem has an EFI System Partition at p1 and HFS+ at p2.

    The flag fix and the mount both use partition 1, so the ESP must go first,
    or the flag fix writes into the ESP and the hfsplus mount fails.
    """
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    stamp = next(step for step in build_plan(_cfg("monterey")) if step.title == "Stamp recovery with Apple icon flavour")
    drop = stamp.command.index("sgdisk -d 1 -s")
    assert planner.ESP_TYPE_GUID in stamp.command
    assert stamp.command.index("truncate -s") < drop < stamp.command.index("HFS+ flags fixed")
    assert drop < stamp.command.index("mount -t hfsplus")


def test_bash_drops_a_leading_esp_before_the_flag_fix() -> None:
    """The bash installer mirrors the planner's ESP drop."""
    from osx_proxmox_next.planner import ESP_TYPE_GUID
    script = (Path(__file__).resolve().parents[1] / "scripts/bash/osx-proxmox-next.sh").read_text()
    drop = script.index('sgdisk -d 1 -s "$RECOVERY_RAW"')
    assert ESP_TYPE_GUID in script[drop - 200:drop]
    assert drop < script.index("print('HFS+ flags fixed')")


def test_build_plan_cpu_model_override(monkeypatch) -> None:
    """--cpu-model override is used in hardware profile."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", model=151, needs_emulated=True))
    cfg = _cfg("sequoia")
    cfg.cpu_model = "Skylake-Server-IBRS"
    steps = build_plan(cfg)
    profile = next(step for step in steps if step.title == "Apply macOS hardware profile")
    assert "Skylake-Server-IBRS" in profile.command
    assert "Cascadelake" not in profile.command


# ── Destroy Plan Tests ─────────────────────────────────────────────


def test_build_destroy_plan_basic() -> None:
    steps = build_destroy_plan(106)
    assert len(steps) == 2
    assert steps[0].title == "Stop VM"
    assert steps[1].title == "Destroy VM"
    assert "qm stop 106" in steps[0].command
    assert "qm destroy 106" in steps[1].command
    assert "--purge" not in steps[1].command


def test_build_destroy_plan_with_purge() -> None:
    steps = build_destroy_plan(106, purge=True)
    assert "--purge" in steps[1].command


def test_build_destroy_plan_risk_levels() -> None:
    steps = build_destroy_plan(200)
    assert steps[0].risk == "warn"
    assert steps[1].risk == "warn"


def test_build_destroy_plan_vmid_in_commands() -> None:
    steps = build_destroy_plan(42)
    assert "42" in steps[0].command
    assert "42" in steps[1].command


def test_fetch_vm_info_exists() -> None:
    class FakeAdapter:
        def run(self, argv):
            if argv[1] == "status":
                return CommandResult(ok=True, returncode=0, output="status: running")
            if argv[1] == "config":
                return CommandResult(ok=True, returncode=0, output="name: macos-test\ncores: 8\nmemory: 16384")
            return CommandResult(ok=False, returncode=1, output="")

    info = fetch_vm_info(106, adapter=FakeAdapter())
    assert info.vmid == 106
    assert info.name == "macos-test"
    assert info.status == "running"
    assert "cores: 8" in info.config_raw


def test_fetch_vm_info_stopped() -> None:
    class FakeAdapter:
        def run(self, argv):
            if argv[1] == "status":
                return CommandResult(ok=True, returncode=0, output="status: stopped")
            if argv[1] == "config":
                return CommandResult(ok=True, returncode=0, output="name: macos-vm\ncores: 4")
            return CommandResult(ok=False, returncode=1, output="")

    info = fetch_vm_info(200, adapter=FakeAdapter())
    assert info.status == "stopped"
    assert info.name == "macos-vm"


def test_fetch_vm_info_not_found() -> None:
    class FakeAdapter:
        def run(self, argv):
            return CommandResult(ok=False, returncode=255, output="Configuration file not found")

    info = fetch_vm_info(999, adapter=FakeAdapter())
    assert info is None


def test_fetch_vm_info_config_failure() -> None:
    class FakeAdapter:
        def run(self, argv):
            if argv[1] == "status":
                return CommandResult(ok=True, returncode=0, output="status: stopped")
            return CommandResult(ok=False, returncode=1, output="")

    info = fetch_vm_info(300, adapter=FakeAdapter())
    assert info.config_raw == ""
    assert info.name == ""


def test_build_plan_apple_services_patches_platforminfo(monkeypatch) -> None:
    """When apple_services=True, PlatformInfo fields must appear in OC build script."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = True
    steps = build_plan(cfg)
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "PlatformInfo" in build.command
    assert "SystemSerialNumber" in build.command
    assert "MLB" in build.command
    assert "ROM" in build.command
    assert "UpdateSMBIOS" in build.command
    assert "UpdateDataHub" in build.command


def test_build_plan_no_apple_services_no_platforminfo(monkeypatch) -> None:
    """When apple_services=False, PlatformInfo must NOT appear in OC build script."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = False
    steps = build_plan(cfg)
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert "PlatformInfo" not in build.command


def test_build_plan_apple_services_rom_derived_from_mac(monkeypatch) -> None:
    """When apple_services=True, ROM must be derived from static MAC."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = True
    steps = build_plan(cfg)
    # ROM should equal MAC without colons
    expected_rom = cfg.static_mac.replace(":", "")[:12].upper()
    assert cfg.smbios_rom == expected_rom
    # Build script should contain the derived ROM
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    assert expected_rom in build.command


def test_build_plan_apple_services_mac_propagated_from_smbios(monkeypatch) -> None:
    """_smbios_steps propagates MAC to config.static_mac so _apple_services_steps reuses it."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = True
    steps = build_plan(cfg)
    # MAC set by _smbios_steps should be reused: verify ROM matches MAC
    mac_hex = cfg.static_mac.replace(":", "").upper()
    assert cfg.smbios_rom == mac_hex
    # Verify the MAC appears in the net0 step
    net_step = next(step for step in steps if step.title == "Configure static MAC for Apple services")
    assert cfg.static_mac in net_step.command


def test_build_plan_disables_balloon() -> None:
    """macOS doesn't support balloon driver: must be disabled."""
    steps = build_plan(_cfg("sequoia"))
    create = next(step for step in steps if step.title == "Create VM shell")
    assert "--balloon 0" in create.command


def test_build_plan_enables_guest_agent() -> None:
    """QEMU guest agent should be enabled for graceful shutdown."""
    steps = build_plan(_cfg("sequoia"))
    create = next(step for step in steps if step.title == "Create VM shell")
    assert "--agent enabled=1" in create.command


def test_build_plan_uses_vmxnet3_nic() -> None:
    """NIC must be vmxnet3 (native macOS driver) with firewall=0."""
    steps = build_plan(_cfg("sequoia"))
    create = next(step for step in steps if step.title == "Create VM shell")
    assert "vmxnet3" in create.command
    assert "firewall=0" in create.command
    assert "virtio,bridge" not in create.command


def test_build_plan_uses_virtio0_disk() -> None:
    """Main disk must be virtio0 with writeback cache and iothread.

    cache=writeback avoids the O_DIRECT path that corrupted stage-2
    installs on some ZFS hosts (issue #117).
    """
    steps = build_plan(_cfg("sequoia"))
    disk = next(step for step in steps if step.title == "Create main disk")
    assert "--virtio0" in disk.command
    assert "cache=writeback" in disk.command
    assert "iothread=1" in disk.command
    assert "--sata0" not in disk.command


def test_build_plan_import_detects_pve_version() -> None:
    """Import steps must detect PVE 9.x 'qm disk import' vs legacy 'qm importdisk'."""
    steps = build_plan(_cfg("sequoia"))
    oc_import = next(step for step in steps if step.title == "Import and attach OpenCore disk")
    assert "IMPORT_CMD" in oc_import.command
    assert "qm disk import" in oc_import.command
    rec_import = next(step for step in steps if step.title == "Import and attach macOS recovery")
    assert "IMPORT_CMD" in rec_import.command


def test_build_plan_apple_services_uses_vmxnet3(monkeypatch) -> None:
    """Apple Services static MAC step must also use vmxnet3."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = True
    steps = build_plan(cfg)
    net_step = next(step for step in steps if step.title == "Configure static MAC for Apple services")
    assert "vmxnet3" in net_step.command
    assert "firewall=0" in net_step.command


def test_build_plan_oc_validates_losetup(monkeypatch) -> None:
    """OC build script must validate losetup output and retry partprobe."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    cmd = build.command
    assert '[ -b "$SRC_LOOP" ]' in cmd
    assert '[ -b "$DEST_LOOP" ]' in cmd
    assert "for _i in" in cmd
    assert "mountpoint -q" in cmd


def test_build_plan_oc_cleans_stale_dest_loops(monkeypatch) -> None:
    """OC build must clean stale loops for both source ISO and destination disk."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    cmd = build.command
    # Must have at least 2 losetup -j calls (source + dest stale cleanup)
    assert cmd.count("losetup -j") >= 2


def test_build_plan_recovery_validates_losetup(monkeypatch) -> None:
    """Recovery stamp step must validate losetup, check partitions, and verify mount."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    stamp = next(step for step in steps if step.title == "Stamp recovery with Apple icon flavour")
    cmd = stamp.command
    assert '[ -b "$RLOOP" ]' in cmd
    assert "mountpoint -q" in cmd
    assert "losetup -j" in cmd


def test_build_plan_oc_error_messages_actionable(monkeypatch) -> None:
    """Error paths must include diagnostic hints (modprobe loop or losetup -a)."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    cmd = build.command
    assert "modprobe loop" in cmd or "losetup -a" in cmd


def test_build_plan_blkid_fallback_warns(monkeypatch) -> None:
    """When blkid finds no vfat partition, a WARN must be emitted before raw mount."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    build = next(step for step in steps if step.title == "Build OpenCore boot disk")
    cmd = build.command
    assert "WARN" in cmd


def test_fetch_vm_info_no_name_in_config() -> None:
    class FakeAdapter:
        def run(self, argv):
            if argv[1] == "status":
                return CommandResult(ok=True, returncode=0, output="status: stopped")
            if argv[1] == "config":
                return CommandResult(ok=True, returncode=0, output="cores: 4\nmemory: 8192")
            return CommandResult(ok=False, returncode=1, output="")

    info = fetch_vm_info(400, adapter=FakeAdapter())
    assert info.name == ""


# ── Phase 4: Defensive pattern tests ─────────────────────────────────


def test_build_plan_oc_plistlib_sed_fix(monkeypatch) -> None:
    """Verify generated bash includes sed to fix self-closing XML tags."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    oc = next(s for s in steps if "Build OpenCore" in s.title)
    assert "sed -i" in oc.command
    assert "<array/>" in oc.command
    assert "<array></array>" in oc.command
    assert "<dict/>" in oc.command
    assert "<data/>" in oc.command


def test_build_plan_oc_smbios_sanitized(monkeypatch) -> None:
    """Verify SMBIOS values with special chars don't break generated bash."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.apple_services = True
    cfg.smbios_serial = "C02VALID1234"
    cfg.smbios_uuid = "12345678-1234-1234-1234-123456789ABC"
    cfg.smbios_mlb = "C0212345ABCDEFGH0"
    cfg.smbios_rom = "AABBCCDDEEFF"
    cfg.smbios_model = "MacPro7,1"
    steps = build_plan(cfg)
    oc = next(s for s in steps if "Build OpenCore" in s.title)
    # Sanitizer preserves commas (MacPro7,1 stays MacPro7,1)
    assert "C02VALID1234" in oc.command
    assert "MacPro7,1" in oc.command


def test_build_plan_paths_quoted(monkeypatch) -> None:
    """Verify path interpolations are quoted in shell commands."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    steps = build_plan(_cfg("sequoia"))
    # Check OC build step quotes opencore_path and dest
    build = next(s for s in steps if "Build OpenCore" in s.title)
    cmd = build.command
    # Paths should be shell-quoted (shlex.quote uses single quotes for safe paths)
    assert "losetup -fP --show " in cmd
    assert "dd if=/dev/zero of=" in cmd
    assert "sgdisk -Z " in cmd
    # Import step should shell-quote disk paths
    oc_import = next(s for s in steps if s.title == "Import and attach OpenCore disk")
    assert "'" in oc_import.command or '"' in oc_import.command


def test_sanitize_smbios_strips_comma_for_non_model() -> None:
    """Commas must be stripped from serial/UUID/MLB/ROM but preserved in model."""
    from osx_proxmox_next.smbios_planner import _sanitize_smbios
    # Model allows commas
    assert _sanitize_smbios("MacPro7,1", allow_comma=True) == "MacPro7,1"
    # Serial/MLB/ROM/UUID must not have commas
    assert _sanitize_smbios("C02,FAKE", allow_comma=False) == "C02FAKE"
    assert _sanitize_smbios("ABC';echo pwned", allow_comma=False) == "ABCechopwned"


# ── Extracted helper tests ────────────────────────────────────────


def test_plist_patch_script_default() -> None:
    """Default plist patch includes security settings and VirtualSMC."""
    script = _plist_patch_script()
    assert "ScanPolicy" in script
    assert "DmgLoading" in script
    assert "SecureBootModel" in script
    assert "VirtualSMC" in script
    assert "RequestBootVarRouting" in script
    assert "AppleCpuPmCfgLock" not in script
    assert "PlatformInfo" not in script


def test_plist_patch_script_amd() -> None:
    """AMD patch adds kernel quirks."""
    script = _plist_patch_script(is_amd=True)
    assert "AppleCpuPmCfgLock" in script
    assert "AppleXcpmCfgLock" in script


def test_plist_patch_script_verbose_boot() -> None:
    """Verbose boot adds -v flag to boot-args."""
    script = _plist_patch_script(verbose_boot=True)
    assert "-v" in script
    no_verbose = _plist_patch_script(verbose_boot=False)
    assert "revblock=pci -v" not in no_verbose


def test_plist_patch_script_platforminfo() -> None:
    """Apple services adds PlatformInfo block."""
    script = _plist_patch_script(
        apple_services=True,
        smbios_serial="C02VALID1234",
        smbios_model="MacPro7,1",
        smbios_uuid="12345678-1234-1234-1234-123456789ABC",
        smbios_mlb="C0234567890ABCDEF",
        smbios_rom="AABBCCDDEEFF",
    )
    assert "PlatformInfo" in script
    assert "SystemSerialNumber" in script
    assert "C02VALID1234" in script
    assert "MacPro7,1" in script


def test_loop_cleanup_script_contains_trap() -> None:
    from pathlib import Path
    script = _loop_cleanup_script(Path("/tmp/oc.iso"), Path("/tmp/dest.img"))
    assert "trap" in script
    assert "SRC_LOOP" in script
    assert "DEST_LOOP" in script
    assert "losetup -d" in script


def test_mount_source_oc_script() -> None:
    from pathlib import Path
    script = _mount_source_oc_script(Path("/tmp/oc.iso"))
    assert "losetup -fP --show" in script
    assert "blkid" in script
    assert "vfat" in script
    assert "$OC_SRC" in script


def test_format_dest_oc_script() -> None:
    from pathlib import Path
    script = _format_dest_oc_script(Path("/tmp/dest.img"))
    assert "sgdisk" in script
    assert "mkfs.fat" in script
    assert "OPENCORE" in script
    assert "$OC_DEST" in script


def test_build_plan_oc_base64_no_newlines(monkeypatch) -> None:
    """Verify planner SMBIOS step uses base64 without line wrapping."""
    import base64
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    cfg.smbios_serial = "C02LNGSERL12"
    cfg.smbios_uuid = "12345678-1234-1234-1234-123456789ABC"
    cfg.smbios_model = "MacPro7,1"
    steps = build_plan(cfg)
    smbios = next(s for s in steps if s.title == "Set SMBIOS identity")
    # Encoded values should not contain newlines (Python base64 doesn't wrap)
    encoded = base64.b64encode(b"C02LNGSERL12").decode()
    assert "\n" not in encoded
    assert f"serial={encoded}" in smbios.command


def test_build_plan_net_model_vmxnet3_default() -> None:
    """Default VmConfig uses vmxnet3 in VM creation step."""
    cfg = _cfg("sequoia")
    steps = build_plan(cfg)
    create = next(s for s in steps if s.title == "Create VM shell")
    assert "vmxnet3,bridge=vmbr0,firewall=0" in create.command


def test_build_plan_net_model_e1000() -> None:
    """VmConfig with net_model=e1000-82545em passes it into VM creation and Apple services steps."""
    cfg = _cfg("sequoia")
    cfg.net_model = "e1000-82545em"
    cfg.apple_services = True
    steps = build_plan(cfg)
    create = next(s for s in steps if s.title == "Create VM shell")
    assert "e1000-82545em,bridge=vmbr0,firewall=0" in create.command
    mac_step = next(s for s in steps if s.title == "Configure static MAC for Apple services")
    assert "e1000-82545em,bridge=vmbr0" in mac_step.command


def test_build_plan_intel_host_no_kvm_pv_flags(monkeypatch) -> None:
    """Intel -cpu host path must not include KVM paravirt flags (macOS doesn't use them)."""
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(planner, "detect_cpu_info", lambda: _cpu(vendor="Intel", needs_emulated=False))
    cfg = _cfg("sequoia")
    steps = build_plan(cfg)
    profile = next(s for s in steps if s.title == "Apply macOS hardware profile")
    assert "kvm_pv_unhalt" not in profile.command
    assert "kvm_pv_eoi" not in profile.command
    assert "-cpu host" in profile.command


# ---------------------------------------------------------------------------
# build_post_install_plan
# ---------------------------------------------------------------------------

def test_build_post_install_plan_step_order() -> None:
    from osx_proxmox_next.planner import build_post_install_plan
    steps = build_post_install_plan(102)
    assert [s.title for s in steps] == [
        "Verify VM is stopped",
        "Detach recovery disk",
        "Restore boot picker timeout",
        "Set post-install boot order",
    ]


def test_build_post_install_plan_refuses_running_vm() -> None:
    """Mounting the OpenCore disk of a running VM risks corrupting it."""
    from osx_proxmox_next.planner import build_post_install_plan
    cmd = build_post_install_plan(102)[0].command
    assert "qm status" in cmd
    assert "status: stopped" in cmd
    assert "false" in cmd  # must fail the plan, not warn and continue


def test_build_post_install_plan_detaches_ide2() -> None:
    from osx_proxmox_next.planner import build_post_install_plan
    steps = build_post_install_plan(102)
    cmd = steps[1].command
    assert "--delete ide2" in cmd
    assert "'^ide2:'" in cmd  # idempotency guard
    assert "if " in cmd  # propagates qm set failures (not masked by || true)


def test_build_post_install_plan_restores_picker_timeout() -> None:
    """Built with Timeout=0 so a half-done install cannot auto-boot recovery.

    Once recovery is detached auto-boot is safe again, otherwise every future
    boot would sit at the picker waiting for a keypress.
    """
    from osx_proxmox_next.planner import build_post_install_plan
    from osx_proxmox_next.script_renderer import PICKER_TIMEOUT_INSTALLED
    cmd = build_post_install_plan(102)[2].command
    assert f'"Timeout"]={PICKER_TIMEOUT_INSTALLED}' in cmd
    assert "losetup" in cmd and "mount" in cmd
    assert "losetup -d" in cmd  # loop device released on exit
    assert "<array/>" in cmd  # OcXmlLib self-closing-tag fixup


def test_build_post_install_plan_correct_boot_order() -> None:
    from osx_proxmox_next.planner import build_post_install_plan
    steps = build_post_install_plan(102)
    assert f"--boot '{POST_INSTALL_BOOT_ORDER}'" in steps[3].command


def test_build_post_install_plan_targets_correct_vmid() -> None:
    from osx_proxmox_next.planner import build_post_install_plan
    steps = build_post_install_plan(999)
    assert "qm set 999" in steps[1].command
    assert "qm set 999" in steps[3].command


def test_recovery_icon_stamp_is_nonfatal():
    """A cosmetic .VolumeIcon.icns copy failure must never fail the apply:
    Sonoma's BaseSystem ships its own icon and the Linux hfsplus driver can
    refuse to unlink it (cp then dies with File exists)."""
    from osx_proxmox_next.domain import VmConfig
    from osx_proxmox_next.planner import build_plan
    config = VmConfig(vmid=908, name="macos-icon", macos="sonoma", cores=8,
                      memory_mb=16384, disk_gb=128, bridge="vmbr0",
                      storage="local-lvm")
    steps = build_plan(config)
    stamp = next(s for s in steps if "Stamp recovery" in s.title)
    script = stamp.argv[-1]
    assert 'cat "$ICON" >' in script
    assert script.count("cosmetic") >= 2  # label AND icon are both non-fatal
    # the old fatal forms must be gone, and no rm may precede the writes:
    # unlinking on linux-hfsplus corrupts the catalog and recreates then fail
    assert 'cp "$ICON" $OC_REC/.VolumeIcon.icns &&' not in script
    assert "rm -f $OC_REC/.VolumeIcon.icns" not in script
    assert "rm -f $OC_REC/System/Library/CoreServices/.contentDetails" not in script
# ---------------------------------------------------------------------------
# VLAN tag on net0
# ---------------------------------------------------------------------------


def _vlan_config(**kwargs):
    from osx_proxmox_next.domain import VmConfig
    base = dict(vmid=907, name="macos-vlan", macos="sequoia", cores=8,
                memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    base.update(kwargs)
    return VmConfig(**base)


def test_create_net0_includes_vlan_tag(tmp_path, monkeypatch):
    from osx_proxmox_next.planner import build_plan
    steps = build_plan(_vlan_config(vlan=20))
    create = next(s for s in steps if s.title == "Create VM shell")
    net0 = create.argv[create.argv.index("--net0") + 1]
    assert net0 == "vmxnet3,bridge=vmbr0,tag=20,firewall=0"


def test_create_net0_untagged_by_default(tmp_path):
    from osx_proxmox_next.planner import build_plan
    steps = build_plan(_vlan_config())
    create = next(s for s in steps if s.title == "Create VM shell")
    net0 = create.argv[create.argv.index("--net0") + 1]
    assert "tag=" not in net0


def test_apple_services_net0_keeps_vlan_tag():
    from osx_proxmox_next.planner import build_plan
    steps = build_plan(_vlan_config(vlan=30, apple_services=True))
    mac_step = next(s for s in steps if "static MAC" in s.title)
    net0 = mac_step.argv[mac_step.argv.index("--net0") + 1]
    assert "tag=30" in net0
    assert "macaddr=" in net0


def _scratch_plan(monkeypatch, tmp_path, tmpdir_name="scratch"):
    import tempfile
    import osx_proxmox_next.planner as planner

    src = Path("/mnt/pve/Tower/template/iso/opencore-osx-proxmox-vm.iso")
    iso_dir = tmp_path / "chosen-iso"
    tmp = tmp_path / tmpdir_name
    monkeypatch.setattr(planner, "resolve_opencore_path", lambda _m, extra_dirs=None: src)
    monkeypatch.setattr(
        planner, "resolve_recovery_or_installer_path",
        lambda _c, extra_dirs=None: iso_dir / "sequoia-recovery.img",
    )
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp))
    cfg = _cfg("sequoia")
    cfg.installer_path = ""
    cfg.iso_dir = str(iso_dir)
    steps = build_plan(cfg)
    build = next(s for s in steps if s.title == "Build OpenCore boot disk")
    imp = next(s for s in steps if s.title == "Import and attach OpenCore disk")
    return src, iso_dir, tmp, build, imp


def test_oc_boot_disk_is_built_in_local_temp_not_beside_source(monkeypatch, tmp_path) -> None:
    src, iso_dir, tmp, build, imp = _scratch_plan(monkeypatch, tmp_path)
    oc_disk = str(tmp / "osx-proxmox-next" / "opencore-sequoia-vm901.img")
    # same path in the build step, the import and the GPT header rewrite
    assert f"dd if=/dev/zero of={oc_disk} bs=1M" in build.command
    assert f"sgdisk -Z {oc_disk}" in build.command
    assert f"qm importdisk 901 {oc_disk} " in imp.command.replace("$IMPORT_CMD", "qm importdisk")
    assert f"dd if={oc_disk} of=\"$DEV\" bs=512 count=2048" in imp.command
    # never under the source dir, the chosen iso dir or any /mnt/pve storage
    for cmd in (build.command, imp.command):
        assert "opencore-sequoia-vm901.img" in cmd
        assert str(src.parent) + "/opencore-sequoia" not in cmd
        assert str(iso_dir) + "/opencore-sequoia" not in cmd
        assert "/mnt/pve/Tower/template/iso/opencore-sequoia" not in cmd


def test_oc_boot_disk_honours_tmpdir(monkeypatch, tmp_path) -> None:
    (tmp_path / "bigtmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "bigtmp"))
    import tempfile
    import osx_proxmox_next.planner as planner
    monkeypatch.setattr(tempfile, "tempdir", None)
    path = planner._oc_scratch_path("sonoma", "7")
    assert path == tmp_path / "bigtmp" / "osx-proxmox-next" / "opencore-sonoma-vm7.img"


def test_oc_boot_disk_is_removed_on_import_and_on_build_failure(monkeypatch, tmp_path) -> None:
    _src, _iso, tmp, build, imp = _scratch_plan(monkeypatch, tmp_path)
    oc_disk = str(tmp / "osx-proxmox-next" / "opencore-sequoia-vm901.img")
    # import step: EXIT trap is armed before anything can fail, and runs after the header rewrite
    script = imp.argv[2]
    assert f"trap 'rm -f {oc_disk}' EXIT" in script
    assert script.index("trap 'rm -f") < script.index("qm set")
    assert script.index("trap 'rm -f") < script.index("dd if=")
    # build step: a failed build removes the half-built disk (executor stops at the failed step)
    assert 'OC_SCRATCH_DISK=' + oc_disk in build.command
    assert '[ -n "$OC_BUILD_OK" ] || rm -f "$OC_SCRATCH_DISK"' in build.command
    assert build.argv[2].rstrip().endswith("&& OC_BUILD_OK=1")
    # the old file is dropped only after stale loop devices were detached
    assert build.command.index("losetup -j") < build.command.index(f"rm -f {oc_disk} &&")


def test_oc_scratch_trap_removes_disk_when_build_fails(tmp_path) -> None:
    import shutil
    import subprocess
    bash = shutil.which("bash")
    dest = tmp_path / "osx-proxmox-next" / "opencore-x-vm1.img"
    from osx_proxmox_next.script_renderer import _build_oc_disk_script
    (tmp_path / "oc.iso").write_text("x")
    script = _build_oc_disk_script(tmp_path / "oc.iso", tmp_path / "rec.img", dest, "sequoia")
    # fake the host tools so the build gets as far as creating the disk, then fails at losetup
    (tmp_path / "bin").mkdir()
    for tool in ("sgdisk", "losetup", "umount", "partprobe"):
        t = tmp_path / "bin" / tool
        t.write_text("#!/bin/sh\n[ \"$(basename $0)\" = losetup ] && [ \"$1\" = -fP ] && exit 1\nexit 0\n")
        t.chmod(0o755)
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    res = subprocess.run([bash, "-c", script.replace("count=1024", "count=1")], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert dest.parent.is_dir()
    assert not dest.exists()


def test_oc_scratch_script_refuses_a_symlinked_scratch_dir(tmp_path) -> None:
    import shutil
    import subprocess
    from osx_proxmox_next.script_renderer import _build_oc_disk_script
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / "osx-proxmox-next").symlink_to(real)
    dest = tmp_path / "osx-proxmox-next" / "opencore-x-vm1.img"
    script = _build_oc_disk_script(tmp_path / "oc.iso", tmp_path / "rec.img", dest, "sequoia")
    res = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True)
    assert res.returncode == 1
    assert "cannot use scratch folder" in res.stdout
    assert list(real.iterdir()) == []


def _trap_harness(tmp_path, body: str):
    """Real cleanup/trap fragment plus a stand-in build body, host tools stubbed."""
    from osx_proxmox_next.script_renderer import _loop_cleanup_script
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for tool in ("losetup", "umount"):
        t = bindir / tool
        t.write_text("#!/bin/sh\nexit 0\n")
        t.chmod(0o755)
    disk = tmp_path / "scratch" / "opencore-x-vm1.img"
    disk.parent.mkdir(exist_ok=True)
    disk.write_text("disk")
    script = _loop_cleanup_script(tmp_path / "oc.iso", disk) + body
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    return script, env, disk


def test_oc_trap_keeps_disk_after_a_successful_build(tmp_path) -> None:
    import shutil
    import subprocess
    script, env, disk = _trap_harness(tmp_path, "true && OC_BUILD_OK=1")
    res = subprocess.run([shutil.which("bash"), "-c", script], env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert disk.exists()


def test_oc_trap_removes_disk_after_a_failing_build(tmp_path) -> None:
    import shutil
    import subprocess
    script, env, disk = _trap_harness(tmp_path, "false && OC_BUILD_OK=1")
    res = subprocess.run([shutil.which("bash"), "-c", script], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert not disk.exists()


def test_oc_trap_removes_disk_when_the_build_is_sigterm_killed(tmp_path) -> None:
    import os
    import shutil
    import signal
    import subprocess
    import time
    ready = tmp_path / "ready"
    script, env, disk = _trap_harness(tmp_path, f"touch {ready} && sleep 30 && OC_BUILD_OK=1")
    proc = subprocess.Popen([shutil.which("bash"), "-c", script], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        assert ready.exists()
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert not disk.exists()


def test_oc_build_script_stops_when_the_source_image_is_missing(tmp_path) -> None:
    import shutil
    import subprocess
    from osx_proxmox_next.script_renderer import _build_oc_disk_script
    dest = tmp_path / "osx-proxmox-next" / "opencore-x-vm1.img"
    script = _build_oc_disk_script(tmp_path / "missing.iso", tmp_path / "rec.img", dest, "sequoia")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("sgdisk", "losetup", "umount", "partprobe"):
        t = bindir / tool
        t.write_text("#!/bin/sh\ntouch \"$0.called\"\nexit 0\n")
        t.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    res = subprocess.run([shutil.which("bash"), "-c", script.replace("count=1024", "count=1")],
                         env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "OpenCore ISO not found" in res.stdout
    assert not dest.exists()
    assert list(bindir.glob("*.called")) == []
