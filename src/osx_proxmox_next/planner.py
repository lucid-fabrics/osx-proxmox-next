from __future__ import annotations

from dataclasses import dataclass
import tempfile
from pathlib import Path
from shlex import quote as shquote

from .assets import resolve_opencore_path, resolve_recovery_or_installer_path
from .defaults import CpuInfo, detect_cpu_info
from .domain import SUPPORTED_MACOS, VmConfig, PlanStep, EditChanges, validate_config
from .infrastructure import VmInfo, fetch_vm_info  # noqa: F401 (re-exported, callers import them from here)
from .script_renderer import (
    PICKER_TIMEOUT_INSTALLED,
    _APPLE_OSK,
    OC_SCRATCH_DIRNAME,
    _build_oc_disk_script,
    _partprobe_retry_snippet,
)
from .smbios import generate_mac, generate_smbios, generate_vmgenid
from .smbios_planner import (
    _encode_smbios_value,
    _populate_smbios,
)

POST_INSTALL_BOOT_ORDER = "order=ide0;virtio0"
# GPT type GUID of an EFI System Partition (Monterey's BaseSystem has one ahead of the HFS+ volume)
ESP_TYPE_GUID = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"

# Bare Penryn lacks SSE4.2, POPCNT, AVX and AVX2, which every supported macOS
# needs: recovery hangs on the Apple logo at 0% and never reaches its UI
# (issue #142). Keep the model, add back what macOS requires; "check" only
# warns when the host lacks one (no AVX2 before Haswell, CryptexFixup covers it).
_PENRYN_FEATURES = ",+ssse3,+sse4.2,+popcnt,+avx,+avx2,+aes,+fma,+bmi1,+bmi2,+xsave,+xsaveopt,check"

def _cpu_args(cpu: CpuInfo, override: str = "") -> str:
    """Return QEMU -cpu flag tailored to host CPU.

    If *override* is provided (e.g. ``Skylake-Server-IBRS``), it is used
    directly as the -cpu model with standard KVM flags.

    AMD always uses Cascadelake-Server emulation (no native macOS support).
    Intel hybrid CPUs (12th gen+) also need Cascadelake-Server because macOS
    hardware validation fails on P+E core topology with correct SMBIOS.

    Non-hybrid Intel uses ``-cpu host`` for native passthrough, except
    multi-socket-capable Xeons (E5/E7 v2-v4 HEDT and Scalable
    Platinum/Gold/Silver/Bronze), which get a fixed emulated model instead
    (see ``defaults._xeon_hedt_cpu_model``) to avoid an XNU scheduler
    livelock under heavy multithreaded I/O.

    """
    if override:
        return (
            f"-cpu {override},"
            "kvm=on,"
            "vendor=GenuineIntel,"
            "+invtsc,"
            "vmware-cpuid-freq=on"
            + (_PENRYN_FEATURES if override == "Penryn" else "")
        )
    if cpu.needs_emulated_cpu:
        return (
            "-cpu Cascadelake-Server,"
            "vendor=GenuineIntel,"
            "+invtsc,"
            "-pcid,"
            "-hle,-rtm,"
            "-avx512f,-avx512dq,-avx512cd,-avx512bw,-avx512vl,-avx512vnni,"
            "kvm=on,"
            "vmware-cpuid-freq=on"
        )
    if cpu.xeon_hedt_model:
        return (
            f"-cpu {cpu.xeon_hedt_model},"
            "kvm=on,"
            "vendor=GenuineIntel,"
            "+invtsc,"
            "vmware-cpuid-freq=on"
        )
    # +kvm_pv_unhalt and +kvm_pv_eoi are KVM paravirtualization hints that macOS
    # does not implement. They are no-ops at best and can cause instability on
    # some firmware versions. Omit them for a cleaner passthrough profile.
    return "-cpu host,kvm=on,vendor=GenuineIntel,+hypervisor,+invtsc,vmware-cpuid-freq=on"


def _oc_scratch_path(macos: str, vmid: str) -> Path:
    """Host-local path for the per-VM OpenCore boot disk, a build intermediate.

    It lives in the tool's own folder under the system temp dir (TMPDIR is
    honoured, like mktemp does in the bash installer), never next to the source
    image: that can sit on slow, shared or read-only ISO storage. The import
    step removes it again.
    """
    return Path(tempfile.gettempdir()) / OC_SCRATCH_DIRNAME / f"opencore-{macos}-vm{vmid}.img"


def build_plan(config: VmConfig) -> list[PlanStep]:
    issues = validate_config(config)
    if issues:
        raise ValueError(f"Invalid VM config: {'; '.join(issues)}")

    meta = SUPPORTED_MACOS[config.macos]
    vmid = str(config.vmid)

    extra_dirs = [Path(config.iso_dir)] if config.iso_dir else []
    recovery_raw = resolve_recovery_or_installer_path(config, extra_dirs=extra_dirs)
    opencore_path = resolve_opencore_path(config.macos, extra_dirs=extra_dirs)
    oc_disk = _oc_scratch_path(config.macos, vmid)

    macos_label = meta["label"]
    cpu = detect_cpu_info()
    cpu_flag = _cpu_args(cpu, override=config.cpu_model)
    # AMD needs kernel patches (AppleCpuPmCfgLock / AppleXcpmCfgLock).
    # Hybrid Intel does NOT, it only needs Cascadelake-Server emulation.
    is_amd = cpu.vendor == "AMD"

    # Pre-generate SMBIOS identity so downstream steps just read config fields.
    config = _populate_smbios(config)

    ctx = _DiskBuildContext(
        config=config,
        vmid=vmid,
        is_amd=is_amd,
        recovery_raw=recovery_raw,
        opencore_path=opencore_path,
        oc_disk=oc_disk,
    )
    steps = [
        *_network_steps(config, vmid, cpu_flag),
        *_disk_steps(ctx, macos_label),
        *_boot_steps(config, vmid),
    ]

    if meta["channel"] == "preview":
        steps.insert(
            0,
            PlanStep(
                title="Preview warning",
                argv=[
                    "echo",
                    f"Notice: {meta['label']} uses preview assets. Verify OpenCore and recovery sources before production use.",
                ],
                risk="warn",
            ),
        )
    return steps


def _net0_value(config: VmConfig, macaddr: str = "") -> str:
    """Build the qm net0 value, honoring the optional VLAN tag."""
    mac = f",macaddr={macaddr}" if macaddr else ""
    tag = f",tag={config.vlan}" if config.vlan else ""
    return f"{config.net_model},bridge={config.bridge}{mac}{tag},firewall=0"


def _network_steps(config: VmConfig, vmid: str, cpu_flag: str) -> list[PlanStep]:
    """VM shell creation with network and CPU config."""
    return [
        PlanStep(
            title="Create VM shell",
            argv=[
                "qm", "create", vmid,
                "--name", config.name,
                # the release goes into the description, as the bash installer does: whatever the VM is called, the tool
                # finds it again (driver updates and card setups need to know which macOS the Mac runs)
                "--description", f"{SUPPORTED_MACOS[config.macos]['label']} VM (made by osx-proxmox-next)",
                "--ostype", "other",
                "--machine", "q35",
                "--bios", "ovmf",
                "--cores", str(config.cores),
                "--sockets", "1",
                "--memory", str(config.memory_mb),
                "--cpu", "host",
                "--balloon", "0",
                "--agent", "enabled=1",
                "--net0", _net0_value(config),
            ],
        ),
        PlanStep(
            title="Apply macOS hardware profile",
            argv=[
                "qm", "set", vmid,
                "--args",
                f'-device isa-applesmc,osk="{_APPLE_OSK}" '
                "-smbios type=2 -device qemu-xhci -device usb-kbd -device usb-tablet "
                "-global nec-usb-xhci.msi=off -global ICH9-LPC.acpi-pci-hotplug-with-bridge-support=off "
                f"{cpu_flag}",
                "--vga", "std",
                "--tablet", "1",
                "--scsihw", "virtio-scsi-pci",
            ],
        ),
        *_smbios_steps(config, vmid),
        *_apple_services_steps(config, vmid),
    ]


@dataclass
class _DiskBuildContext:
    """Shared parameters for disk-building plan steps."""
    config: VmConfig
    vmid: str
    is_amd: bool
    recovery_raw: Path
    opencore_path: Path
    oc_disk: Path


def _opencore_steps(ctx: _DiskBuildContext) -> list[PlanStep]:
    """Build and import the OpenCore EFI disk."""
    return [
        PlanStep(
            title="Build OpenCore boot disk",
            argv=[
                "bash", "-c",
                _build_oc_disk_script(
                    ctx.opencore_path, ctx.recovery_raw, ctx.oc_disk, ctx.config.macos,
                    ctx.is_amd, ctx.config.cores, ctx.config.verbose_boot,
                    apple_services=ctx.config.apple_services,
                    smbios_serial=ctx.config.smbios_serial,
                    smbios_uuid=ctx.config.smbios_uuid,
                    smbios_mlb=ctx.config.smbios_mlb,
                    smbios_rom=ctx.config.smbios_rom,
                    smbios_model=ctx.config.smbios_model,
                ),
            ],
        ),
        PlanStep(
            title="Import and attach OpenCore disk",
            argv=[
                "bash", "-c",
                # The scratch disk is only needed until the GPT header rewrite below.
                # An EXIT trap removes it on success and on failure of any command.
                f"trap 'rm -f {shquote(str(ctx.oc_disk))}' EXIT; "
                "if qm disk import --help >/dev/null 2>&1; then IMPORT_CMD='qm disk import'; else IMPORT_CMD='qm importdisk'; fi && "
                f'REF=$($IMPORT_CMD {shquote(ctx.vmid)} {shquote(str(ctx.oc_disk))} {shquote(ctx.config.storage)} 2>&1 | '
                "grep 'successfully imported' | grep -oP \"'\\K[^']+\") && "
                f'qm set {shquote(ctx.vmid)} --ide0 "$REF",media=disk && '
                # Fix GPT header corruption from thin-provisioned LVM importdisk.
                # Ceph/RBD imports via qemu-img convert preserve the header
                # correctly, so the rewrite is only needed for non-RBD paths.
                # (qemu-img dd would try to create a new RBD image and fail
                # with "File exists" because qm importdisk already created it.)
                'DEV=$(pvesm path "$REF") && '
                + activate_volume_snippet("DEV") +
                f'if [[ "$DEV" != rbd:* ]]; then '
                f'dd if={shquote(str(ctx.oc_disk))} of="$DEV" bs=512 count=2048 conv=notrunc 2>/dev/null; '
                f'fi',
            ],
        ),
    ]


def _recovery_steps(
    config: VmConfig,
    vmid: str,
    recovery_raw: Path,
    macos_label: str,
) -> list[PlanStep]:
    """Stamp and import the macOS recovery image."""
    return [
        PlanStep(
            title="Stamp recovery with Apple icon flavour",
            argv=[
                "bash", "-c",
                # Trap to clean up loop device and temp dir on failure
                "RLOOP=''; OC_REC=$(mktemp -d) && "
                "trap '[ -n \"$RLOOP\" ] && { umount $OC_REC 2>/dev/null; losetup -d $RLOOP 2>/dev/null; }; rm -rf $OC_REC' EXIT; "
                # Cleanup stale loops from previous failed runs (always runs, before python3)
                f'for lo in $(losetup -j {shquote(str(recovery_raw))} -O NAME --noheadings 2>/dev/null); do '
                'umount -l $lo* 2>/dev/null; losetup -d $lo 2>/dev/null; done; '
                # Fail early with a clear message instead of a losetup cascade
                f'{{ [ -f {shquote(str(recovery_raw))} ] || {{ echo "ERROR: Recovery image not found: '
                f'{shquote(str(recovery_raw))}. Hint: osx-next-cli download --macos {config.macos}"; false; }}; }} && '
                # Pad to a 1MiB boundary: images built by older versions (or by
                # hand) may not be request-alignment multiples, and QEMU then
                # refuses to start. Download-time alignment only covers fresh
                # builds; this covers every image that reaches apply.
                f'SZ=$(stat -c%s {shquote(str(recovery_raw))}) && AL=$(( (SZ + 1048575) / 1048576 * 1048576 )) && '
                f'{{ [ "$AL" -eq "$SZ" ] || truncate -s "$AL" {shquote(str(recovery_raw))}; }} && '
                # Monterey's BaseSystem carries an EFI System Partition ahead
                # of the HFS+ volume. Everything below (and the iGPU/NullMoth
                # staging later) expects the HFS+ volume at partition 1, so
                # drop the ESP and renumber.
                f"if sgdisk -i 1 {shquote(str(recovery_raw))} 2>/dev/null | grep -qi {ESP_TYPE_GUID}; then "
                f"sgdisk -d 1 -s {shquote(str(recovery_raw))} >/dev/null "
                "|| { echo 'ERROR: could not drop the EFI partition from the recovery image'; false; }; fi && "
                # Fix HFS+ dirty/lock flags so Linux mounts read-write,
                # then write OpenCore .contentFlavour + .contentDetails
                f"RECOVERY_IMG={shquote(str(recovery_raw))} python3 -c '"
                "import struct,subprocess,os; "
                "img=os.environ[\"RECOVERY_IMG\"]; "
                "out=subprocess.check_output([\"sgdisk\",\"-i\",\"1\",img],text=True); "
                "start=int([l for l in out.splitlines() if \"First sector\" in l][0].split(\":\")[1].split(\"(\")[0].strip()); "
                "off=start*512+1024+4; "
                "f=open(img,\"r+b\"); f.seek(off); "
                "a=struct.unpack(\">I\",f.read(4))[0]; "
                "a=(a|0x100)&~0x800; "
                "f.seek(off); f.write(struct.pack(\">I\",a)); "
                "f.close(); print(\"HFS+ flags fixed\")' && "
                f'RLOOP=$(losetup -fP --show {shquote(str(recovery_raw))}) && '
                "{ [ -b \"$RLOOP\" ] || { echo 'ERROR: losetup failed for "
                "recovery image. Hints: modprobe loop; losetup -a; ls /dev/loop*'; false; }; } && "
                # Retry partprobe up to 5 times for slow storage (partprobe first, then check)
                f"{_partprobe_retry_snippet('RLOOP')} && "
                "{ [ -b \"${RLOOP}p1\" ] || { echo \"ERROR: ${RLOOP}p1 not found after partprobe. "
                "Hint: Try running the script again (slow storage)\"; false; }; } && "
                "mount -t hfsplus -o rw ${RLOOP}p1 $OC_REC && "
                "{ mountpoint -q $OC_REC || { echo \"ERROR: $OC_REC is not mounted. "
                "Hints: file ${RLOOP}p1; blkid ${RLOOP}p1; dmesg | tail -5\"; false; }; } && "
                # Set custom name via .contentDetails in blessed directory.
                # NEVER rm first: unlinking on the Linux hfsplus driver can
                # leave a stale catalog entry that makes any recreate fail
                # with EEXIST (hit on Sonoma's BaseSystem). Overwrite through
                # the existing file instead, and treat failure as cosmetic:
                # the label and icon only affect how the picker entry looks.
                "mkdir -p $OC_REC/System/Library/CoreServices && "
                f"{{ printf '%s' '{macos_label}' > $OC_REC/System/Library/CoreServices/.contentDetails 2>/dev/null "
                "&& echo 'Recovery label stamped'; } "
                "|| echo 'WARN: .contentDetails stamp failed (cosmetic), continuing'; "
                # Copy macOS installer icon as .VolumeIcon.icns for boot picker
                "ICON=$(find $OC_REC -path '*/Install macOS*/Contents/Resources/InstallAssistant.icns' 2>/dev/null | head -1) && "
                "if [ -n \"$ICON\" ]; then "
                "{ cat \"$ICON\" > $OC_REC/.VolumeIcon.icns 2>/dev/null && "
                "echo \"Volume icon set from $ICON\"; } "
                "|| echo \"WARN: volume icon copy failed (cosmetic), continuing\"; "
                "else echo \"No InstallAssistant.icns found, using default icon\"; fi && "
                "{ umount $OC_REC || umount -l $OC_REC; } && losetup -d $RLOOP",
            ],
        ),
        PlanStep(
            title="Import and attach macOS recovery",
            argv=[
                "bash", "-c",
                "if qm disk import --help >/dev/null 2>&1; then IMPORT_CMD='qm disk import'; else IMPORT_CMD='qm importdisk'; fi && "
                f'REF=$($IMPORT_CMD {shquote(vmid)} {shquote(str(recovery_raw))} {shquote(config.storage)} 2>&1 | '
                "grep 'successfully imported' | grep -oP \"'\\K[^']+\") && "
                f'qm set {shquote(vmid)} --ide2 "$REF",media=disk',
            ],
        ),
    ]


def _disk_steps(ctx: _DiskBuildContext, macos_label: str) -> list[PlanStep]:
    """EFI disk, main disk, OpenCore build/import, and recovery import."""
    return [
        PlanStep(
            title="Validate storage target",
            argv=[
                "bash", "-c",
                f"STORAGE={shquote(ctx.config.storage)}; "
                'pvesm list "$STORAGE" > /dev/null 2>&1 || '
                '{ echo "ERROR: Storage $STORAGE not found.'
                ' Run pvesm status to list available storages."; false; }',
            ],
        ),
        PlanStep(
            # No TPM: macOS never uses one, and a hanging swtpm can block
            # the first start (issue #161)
            title="Attach EFI disk",
            argv=[
                "qm", "set", ctx.vmid,
                "--efidisk0", f"{ctx.config.storage}:0,efitype=4m,pre-enrolled-keys=0",
            ],
        ),
        PlanStep(
            title="Create main disk",
            argv=[
                "qm", "set", ctx.vmid, "--virtio0",
                # cache=writeback avoids the O_DIRECT path, which corrupted
                # stage-2 installs on some ZFS hosts (issue #117)
                f"{ctx.config.storage}:{ctx.config.disk_gb},cache=writeback,iothread=1",
            ],
        ),
        *_opencore_steps(ctx),
        *_recovery_steps(ctx.config, ctx.vmid, ctx.recovery_raw, macos_label),
    ]


def _boot_steps(config: VmConfig, vmid: str) -> list[PlanStep]:
    """Hardware profile, boot order, and start VM."""
    return [
        PlanStep(
            title="Set boot order",
            argv=["qm", "set", vmid, "--boot", "order=ide2;virtio0;ide0"],
        ),
        PlanStep(
            title="Start VM",
            argv=["qm", "start", vmid],
            risk="action",
        ),
    ]


def build_post_install_plan(vmid: int) -> list[PlanStep]:
    """Detach recovery and point boot at OpenCore.

    Run this as soon as the installer has rebooted once, not only when macOS is
    fully installed. The install-time image ships Timeout=0, so while recovery
    stays attached every reboot stops at the picker with recovery listed ahead
    of the installer and the install never resumes on its own.

    Switches from recovery-first (ide2;virtio0;ide0) to OpenCore-first
    (ide0;virtio0) so the VM boots into the installed macOS via OpenCore.
    Detaches the recovery disk so OpenCore does not show a boot picker.
    """
    vid = str(vmid)
    return [
        PlanStep(
            title="Verify VM is stopped",
            argv=[
                "bash", "-c",
                f"qm status {shquote(vid)} | grep -q 'status: stopped' || "
                f"{{ echo 'ERROR: VM {vid} is running. Stop it first: qm stop {vid}'; false; }}",
            ],
        ),
        PlanStep(
            title="Detach recovery disk",
            argv=[
                "bash", "-c",
                f"if qm config {shquote(vid)} | grep -q '^ide2:'; then "
                f"qm set {shquote(vid)} --delete ide2; fi",
            ],
            risk="action",
        ),
        PlanStep(
            title="Restore boot picker timeout",
            argv=["bash", "-c", restore_picker_timeout_script(vid)],
        ),
        PlanStep(
            title="Set post-install boot order",
            argv=["qm", "set", vid, "--boot", POST_INSTALL_BOOT_ORDER],
        ),
    ]


def activate_volume_snippet(var: str) -> str:
    """Bash that makes the volume at the path in $var usable. PVE 9 no longer activates guest logical volumes at
    boot, and a rolled-back thin volume carries the activation-skip flag, so a stopped VM's disk can be missing
    from /dev. An LV (lvm, lvmthin) is activated with -K; zfs, rbd, files and block paths need nothing.
    Ends with ``&& `` so it chains."""
    return (
        f'{{ case "${var}" in /dev/zvol/*|/dev/rbd*|rbd:*) ;; /dev/*) '
        f'if lvs "${var}" >/dev/null 2>&1; then lvchange -ay -K "${var}" || '
        f'{{ echo "ERROR: could not activate the disk ${var}"; false; }}; fi;; esac; }} && '
    )


def stopped_guard(vid: str) -> str:
    """Bash that fails, saying why, unless ``qm status`` says the VM is stopped. Ends with ``&& `` so it chains."""
    return (f"{{ qm status {shquote(vid)} | grep -q 'status: stopped' || "
            "{ echo 'ERROR: the Mac is not stopped, so its OpenCore disk is not touched.'; false; }; } && ")


def mount_oc_disk_script(vid: str, ro: bool = False, require_stopped: bool = False) -> str:
    """Return bash that loop-mounts the VM's ide0 (OpenCore) disk at $OC_MNT.

    Ends with ``&& `` so a caller appends its own command. A trap on EXIT (also reached by INT
    and TERM) unmounts and detaches the loop device, whatever the outcome. *ro* mounts read only (for
    reading versions); *require_stopped* makes the script itself refuse unless ``qm status``
    says the VM is stopped, so no caller can write the disk of a running Mac.
    """
    q = shquote(vid)
    return (
        (stopped_guard(vid) if require_stopped else "")
        + f"OC_VOL=$(qm config {q} | sed -n 's/^ide0: \\([^,]*\\).*/\\1/p') && "
        "{ [ -n \"$OC_VOL\" ] || { echo 'ERROR: no ide0 (OpenCore) disk found'; false; }; } && "
        "OC_PATH=$(pvesm path \"$OC_VOL\") && "
        + activate_volume_snippet("OC_PATH")
        # the trap is set before the loop device exists, so nothing between losetup and the trap can leak it; it frees
        # the mount (lazily when busy), the loop device and the folder whatever ends the shell (also INT and TERM)
        + "OC_MNT=$(mktemp -d) && export OC_MNT && OC_LOOP='' && "
        "trap '{ umount \"$OC_MNT\" 2>/dev/null || umount -l \"$OC_MNT\" 2>/dev/null; }; "
        "[ -z \"$OC_LOOP\" ] || losetup -d \"$OC_LOOP\" 2>/dev/null; "
        "rmdir \"$OC_MNT\" 2>/dev/null' EXIT && trap 'exit 130' INT TERM && "
        "OC_LOOP=$(losetup -fP --show \"$OC_PATH\") && "
        # losetup -fP does not guarantee the partition node exists yet, the
        # kernel creates it asynchronously and mount fails with
        # "Can't lookup blockdev" on slower storage
        + _partprobe_retry_snippet("OC_LOOP") + " && "
        "{ [ -b \"${OC_LOOP}p1\" ] || { echo \"ERROR: ${OC_LOOP}p1 never appeared\"; "
        "false; }; } && "
        + ('mount -o ro "${OC_LOOP}p1" $OC_MNT && ' if ro else 'mount "${OC_LOOP}p1" $OC_MNT && ')
    )


def restore_picker_timeout_script(vid: str) -> str:
    """Return bash that puts the OpenCore picker back to auto-boot.

    The disk is built with Timeout=0 so a half-finished install can never
    auto-boot recovery. Once recovery is detached there is only one sane entry
    left, so auto-boot is safe again and the VM can start unattended.
    """
    return (
        mount_oc_disk_script(vid)
        + "python3 -c '"
        "import plistlib, os, sys; "
        "p=os.environ[\"OC_MNT\"]+\"/EFI/OC/config.plist\"; "
        "f=open(p,\"rb\"); c=plistlib.load(f); f.close(); "
        f"c[\"Misc\"][\"Boot\"][\"Timeout\"]={PICKER_TIMEOUT_INSTALLED}; "
        "f=open(p,\"wb\"); plistlib.dump(c,f); f.close(); "
        f"sys.stderr.write(\"picker timeout restored to {PICKER_TIMEOUT_INSTALLED}s\\n\")' && "
        # plistlib emits self-closing tags that OpenCore's OcXmlLib rejects
        "sed -i 's|<array/>|<array></array>|g; s|<dict/>|<dict></dict>|g; "
        "s|<data/>|<data></data>|g' $OC_MNT/EFI/OC/config.plist && "
        "sync"
    )




# Old private name, kept because tests import it.
_restore_picker_timeout_script = restore_picker_timeout_script


def _smbios_steps(config: VmConfig, vmid: str) -> list[PlanStep]:
    if config.no_smbios:
        return []
    smbios_value = (
        f"uuid={config.smbios_uuid},"
        f"base64=1,"
        f"serial={_encode_smbios_value(config.smbios_serial)},"
        f"manufacturer={_encode_smbios_value('Apple Inc.')},"
        f"product={_encode_smbios_value(config.smbios_model)},"
        f"family={_encode_smbios_value('Mac')}"
    )
    return [
        PlanStep(
            title="Set SMBIOS identity",
            argv=["qm", "set", vmid, "--smbios1", smbios_value],
        ),
    ]


def _apple_services_steps(config: VmConfig, vmid: str) -> list[PlanStep]:
    """Configure vmgenid and static MAC for Apple services (iMessage, FaceTime, etc.)."""
    if not config.apple_services:
        return []
    return [
        PlanStep(
            title="Configure vmgenid for Apple services",
            argv=["qm", "set", vmid, "--vmgenid", config.vmgenid],
        ),
        PlanStep(
            title="Configure static MAC for Apple services",
            argv=["qm", "set", vmid, "--net0", _net0_value(config, config.static_mac)],
        ),
    ]


# ── VM Destroy (defined before services import to break circular dep) ─


def build_destroy_plan(vmid: int, purge: bool = False) -> list[PlanStep]:
    vid = str(vmid)
    destroy_argv = ["qm", "destroy", vid]
    if purge:
        destroy_argv.append("--purge")
    return [
        PlanStep(title="Stop VM", argv=["qm", "stop", vid], risk="warn"),
        PlanStep(title="Destroy VM", argv=destroy_argv, risk="warn"),
    ]


# ── VM Edit ─────────────────────────────────────────────────────────


def _updated_net0(current_net0: str | None, new_bridge: str, nic_model: str | None) -> str:
    """Build a net0 string that preserves existing params (MAC, VLAN, etc.)
    while updating the bridge.  When *nic_model* is None the existing model is
    kept; when it is explicitly provided the new model is used instead.

    Falls back to a clean ``vmxnet3,bridge=<new_bridge>,firewall=0`` string when
    *current_net0* is unavailable.
    """
    fallback_model = nic_model or "vmxnet3"
    if not current_net0:
        return f"{fallback_model},bridge={new_bridge},firewall=0"

    for line in current_net0.splitlines():
        if not line.startswith("net0:"):
            continue
        raw = line.split(":", 1)[1].strip()
        parts = raw.split(",")
        model_part = parts[0]
        # model_part is either "vmxnet3" or "vmxnet3=XX:XX:XX:XX:XX:XX"
        if "=" in model_part and not model_part.startswith("bridge"):
            existing_model, mac = model_part.split("=", 1)
            chosen_model = nic_model if nic_model is not None else existing_model
            new_model_part = f"{chosen_model}={mac}"
        else:
            chosen_model = nic_model if nic_model is not None else model_part
            new_model_part = chosen_model
        # Replace bridge in remaining params; keep everything else intact
        other: list[str] = []
        bridge_seen = False
        for part in parts[1:]:
            if part.startswith("bridge="):
                other.append(f"bridge={new_bridge}")
                bridge_seen = True
            else:
                other.append(part)
        if not bridge_seen:
            other.append(f"bridge={new_bridge}")
        return ",".join([new_model_part] + other)

    # net0 line not found, fall back to clean config
    return f"{fallback_model},bridge={new_bridge},firewall=0"


def build_edit_plan(
    vmid: int,
    changes: EditChanges,
    start_after: bool = False,
    current_net0: str | None = None,
) -> list[PlanStep]:
    """Generate a plan to modify an existing macOS VM.

    Stops the VM, applies each requested change via ``qm set``/``qm resize``,
    then optionally starts the VM again.  *start_after* is False by default
    so the caller controls when the VM comes back up.
    """
    if not any([changes.name, changes.cores, changes.memory_mb, changes.bridge, changes.disk_gb_add]):
        return []
    vid = str(vmid)
    steps: list[PlanStep] = [
        PlanStep(
            title="Stop VM (if running)",
            argv=["bash", "-c", f"qm status {vid} | grep -q stopped || qm stop {vid}"],
            risk="warn",
        ),
    ]
    if changes.name is not None:
        steps.append(PlanStep(
            title=f"Rename VM to {changes.name}",
            argv=["qm", "set", vid, "--name", changes.name],
        ))
    if changes.cores is not None:
        steps.append(PlanStep(
            title=f"Set CPU cores to {changes.cores}",
            argv=["qm", "set", vid, "--cores", str(changes.cores)],
        ))
    if changes.memory_mb is not None:
        steps.append(PlanStep(
            title=f"Set memory to {changes.memory_mb} MB",
            argv=["qm", "set", vid, "--memory", str(changes.memory_mb)],
        ))
    if changes.bridge is not None:
        net0_val = _updated_net0(current_net0, changes.bridge, changes.nic_model)
        nic_label = changes.nic_model or "existing model"
        steps.append(PlanStep(
            title=f"Update network bridge to {changes.bridge} (NIC: {nic_label})",
            argv=["qm", "set", vid, "--net0", net0_val],
        ))
    if changes.disk_gb_add is not None:
        steps.append(PlanStep(
            title=f"Extend {changes.disk_name} by {changes.disk_gb_add} GB",
            argv=["qm", "resize", vid, changes.disk_name, f"+{changes.disk_gb_add}G"],
            risk="action",
        ))
    if start_after:
        steps.append(PlanStep(
            title="Start VM",
            argv=["qm", "start", vid],
            risk="action",
        ))
    return steps


# ── VM Clone ────────────────────────────────────────────────────────


def _parse_net0(current_net0: str | None) -> tuple[str, str, str]:
    """Extract bridge, NIC model, and VLAN tag from a raw Proxmox VM config dump.

    Returns ``(bridge, net_model, vlan)`` with safe defaults when not found;
    *vlan* is "" when the NIC is untagged.
    """
    bridge = "vmbr0"
    net_model = "vmxnet3"
    vlan = ""
    if not current_net0:
        return bridge, net_model, vlan
    for line in current_net0.splitlines():
        if not line.startswith("net0:"):
            continue
        raw = line.split(":", 1)[1].strip()
        parts = raw.split(",")
        model_part = parts[0]
        if "=" in model_part and not model_part.startswith("bridge"):
            net_model = model_part.split("=", 1)[0]
        elif not model_part.startswith("bridge"):
            net_model = model_part
        for part in parts[1:]:
            if part.startswith("bridge="):
                bridge = part.split("=", 1)[1]
            elif part.startswith("tag="):
                vlan = part.split("=", 1)[1]
        break
    return bridge, net_model, vlan


def build_clone_plan(
    src_vmid: int,
    dst_vmid: int,
    new_name: str | None = None,
    macos: str = "sequoia",
    apple_services: bool = True,
    current_net0: str | None = None,
) -> list[PlanStep]:
    """Generate a plan to clone a macOS VM with a fresh SMBIOS identity.

    Clones via ``qm clone --full``, then injects a newly generated serial,
    UUID, MLB, ROM, and vmgenid so the clone is treated as a distinct machine
    by Apple and by QEMU.  Without this step, iCloud/iMessage silently share
    the source VM's identity and Apple may ban both.
    """
    src = str(src_vmid)
    dst = str(dst_vmid)

    clone_argv = ["qm", "clone", src, dst, "--full"]
    if new_name:
        clone_argv += ["--name", new_name]

    identity = generate_smbios(macos, apple_services=apple_services)

    smbios_value = (
        f"uuid={identity.uuid},"
        f"base64=1,"
        f"serial={_encode_smbios_value(identity.serial)},"
        f"manufacturer={_encode_smbios_value('Apple Inc.')},"
        f"product={_encode_smbios_value(identity.model)},"
        f"family={_encode_smbios_value('Mac')}"
    )

    steps: list[PlanStep] = [
        PlanStep(
            title=f"Full clone: VM {src_vmid} → {dst_vmid}",
            argv=clone_argv,
            risk="action",
        ),
        PlanStep(
            title="Inject fresh SMBIOS identity",
            argv=["qm", "set", dst, "--smbios1", smbios_value],
        ),
    ]

    if apple_services:
        vmgenid = generate_vmgenid()
        steps.append(PlanStep(
            title="Regenerate vmgenid (Apple services isolation)",
            argv=["qm", "set", dst, "--vmgenid", vmgenid],
        ))
        bridge, net_model, vlan = _parse_net0(current_net0)
        fresh_mac = generate_mac()
        tag = f",tag={vlan}" if vlan else ""
        steps.append(PlanStep(
            title="Assign fresh static MAC (Apple services isolation)",
            argv=[
                "qm", "set", dst,
                "--net0", f"{net_model},bridge={bridge},macaddr={fresh_mac}{tag},firewall=0",
            ],
        ))

    return steps
