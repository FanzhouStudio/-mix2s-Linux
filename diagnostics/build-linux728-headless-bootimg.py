#!/usr/bin/env python3
"""Pack a RAM-only Android boot v0 image for headless polaris Linux 7.2.8.

Exposes a USB ConfigFS composite gadget (ACM console + ECM Ethernet) using
idVendor=0x0525 / idProduct=0xa4a7, locks all block devices read-only, logs
pstore state, and never mounts or writes any phone partition.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import stat
import struct
from pathlib import Path

DEFAULT_CMDLINE = (
    "console=ttyGS0,115200n8 earlycon msm.separate_gpu_kms=1 "
    "irqchip.gicv3_pseudo_nmi=1 hardlockup_panic=1 panic=5 rdinit=/init"
)


def align(n: int, p: int) -> int:
    return (n + p - 1) // p * p


def build_init_script(usb_ip: str, usb_ip_bare: str, usb_cidr_net: str, dhcp_start: str, dhcp_end: str) -> str:
    return f"""#!/bin/sh
# RAM-only headless init for Mi MIX 2S (polaris) Linux 7.2.8-polaris-headless.
# Strictly NEVER mounts or writes any persistent phone partition.
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
/bin/busybox mkdir -p /dev/pts /run /tmp /sys/kernel/config /sys/kernel/debug /sys/fs/pstore
/bin/busybox mount -t devpts devpts /dev/pts
/bin/busybox mount -t tmpfs tmpfs /run
/bin/busybox mount -t tmpfs tmpfs /tmp
/bin/busybox mount -t debugfs debugfs /sys/kernel/debug || true
/bin/busybox mount -t pstore pstore /sys/fs/pstore || true
/bin/busybox --install -s /bin

exec >>/run/init.log 2>&1
echo "POLARIS 7.2.8-headless: RAM-only init started"
uname -a
cat /proc/cmdline

# Lock all block devices read-only immediately
for b in /sys/class/block/*; do
    [ -e "$b" ] || continue
    name="${{b##*/}}"
    case "$name" in
        sd*|mmcblk*|nvme*)
            blockdev --setro "/dev/$name" 2>/dev/null || true
            ;;
    esac
done

# Configure lockup/sysrq diagnostics
echo 1 >/proc/sys/kernel/sysrq || true
[ -w /proc/sys/kernel/hardlockup_all_cpu_backtrace ] && echo 1 >/proc/sys/kernel/hardlockup_all_cpu_backtrace || true
[ -w /proc/sys/kernel/softlockup_all_cpu_backtrace ] && echo 1 >/proc/sys/kernel/softlockup_all_cpu_backtrace || true
echo 10 >/proc/sys/kernel/hung_task_timeout_secs 2>/dev/null || true
[ -w /proc/sys/kernel/hung_task_all_cpu_backtrace ] && echo 1 >/proc/sys/kernel/hung_task_all_cpu_backtrace || true

# Record existing pstore/ramoops contents + write fresh marker
echo "=== PSTORE ON BOOT ==="
ls -la /sys/fs/pstore 2>&1 || true
MARKER="POLARIS-HEADLESS-BOOT $(uname -r) cmdline=[$(cat /proc/cmdline)]"
echo "$MARKER" >/dev/kmsg 2>/dev/null || true
if [ -c /dev/pmsg0 ]; then
    echo "$MARKER" >/dev/pmsg0 2>/dev/null || true
    echo "PMSG_WRITE_OK"
else
    echo "PMSG_DEV_MISSING"
fi

# Bring up USB ConfigFS composite gadget: ACM console + ECM Ethernet
setup_usb() {{
    mount -t configfs configfs /sys/kernel/config || return 1
    g=/sys/kernel/config/usb_gadget/polaris_headless
    mkdir -p "$g" || return 1
    echo 0x0525 >"$g/idVendor"
    echo 0xa4a7 >"$g/idProduct"
    echo 0x0200 >"$g/bcdUSB"
    echo 0xEF >"$g/bDeviceClass"
    echo 0x02 >"$g/bDeviceSubClass"
    echo 0x01 >"$g/bDeviceProtocol"
    mkdir -p "$g/strings/0x409" "$g/configs/c.1/strings/0x409"
    echo polaris-linux728-headless >"$g/strings/0x409/serialnumber"
    echo 'Polaris Headless Node' >"$g/strings/0x409/manufacturer"
    echo 'Linux 7.2.8 Headless (ACM+ECM)' >"$g/strings/0x409/product"
    echo 'ACM+ECM' >"$g/configs/c.1/strings/0x409/configuration"
    echo 500 >"$g/configs/c.1/MaxPower"

    mkdir -p "$g/functions/acm.usb0" || return 1
    echo 1 >"$g/functions/acm.usb0/console" || true
    ln -sf "$g/functions/acm.usb0" "$g/configs/c.1/acm.usb0" || return 1

    if mkdir -p "$g/functions/ecm.usb0"; then
        echo 02:70:6f:6c:61:01 >"$g/functions/ecm.usb0/host_addr" || true
        echo 02:70:6f:6c:61:02 >"$g/functions/ecm.usb0/dev_addr" || true
        ln -sf "$g/functions/ecm.usb0" "$g/configs/c.1/ecm.usb0" || true
        echo "ECM_CONFIGURED"
    else
        echo "ECM_UNAVAILABLE"
    fi

    n=0
    while [ "$n" -lt 60 ]; do
        for c in /sys/class/udc/*; do
            [ -e "$c" ] || continue
            [ -z "$(cat "$c/function" 2>/dev/null)" ] || continue
            if echo "${{c##*/}}" >"$g/UDC"; then
                echo READY >/run/usb-status
                echo "USB composite gadget bound: ${{c##*/}}"
                return 0
            fi
        done
        n=$((n+1))
        sleep 1
    done
    echo FAILED >/run/usb-status
    return 1
}}

setup_ecm_net() {{
    n=0
    while [ "$n" -lt 20 ] && [ ! -d /sys/class/net/usb0 ]; do
        sleep 1
        n=$((n+1))
    done
    [ -d /sys/class/net/usb0 ] || {{ echo "ECM_NET_MISSING"; return 0; }}
    ip link set usb0 up 2>/dev/null || ifconfig usb0 up 2>/dev/null || true
    if command -v ip >/dev/null 2>&1; then
        ip addr replace {usb_ip} dev usb0 2>/dev/null || true
    elif command -v ifconfig >/dev/null 2>&1; then
        ifconfig usb0 {usb_ip_bare} netmask 255.255.255.0 up 2>/dev/null || true
    fi
    echo "ECM_IP_SET={usb_ip}"
    # Minimal DHCP without router/DNS so host Wi-Fi stays the sole default route.
    if command -v udhcpd >/dev/null 2>&1; then
        : >/run/udhcpd.leases
        cat >/run/udhcpd.conf <<EOF
start {dhcp_start}
end {dhcp_end}
interface usb0
lease_file /run/udhcpd.leases
option subnet 255.255.255.0
option lease 3600
EOF
        udhcpd -f /run/udhcpd.conf >>/run/udhcpd.log 2>&1 &
        echo "UDHCPD_STARTED {dhcp_start}-{dhcp_end} net={usb_cidr_net}"
    else
        echo "UDHCPD_NOT_IN_BUSYBOX"
    fi
}}

(
    if setup_usb; then
        setup_ecm_net &
        while [ ! -c /dev/ttyGS0 ]; do sleep 1; done
        while :; do
            setsid -c /bin/sh -i </dev/ttyGS0 >/dev/ttyGS0 2>&1
            sleep 1
        done
    fi
) &

while :; do
    sleep 3600
done
"""


def extract_ref_files(boot_bytes: bytes) -> dict[str, bytes]:
    magic, ksz, _kaddr, rsz, _raddr, ssz, _saddr, _taddr, psz, ver, _osver = struct.unpack(
        "<8s10I", boot_bytes[:48]
    )
    if magic != b"ANDROID!" or ver != 0 or psz != 4096 or ssz != 0:
        raise ValueError("Unexpected reference Android boot v0 header")
    roff = psz + align(ksz, psz)
    ram = gzip.decompress(boot_bytes[roff:roff + rsz])
    wanted = {
        "bin/busybox",
        "lib/firmware/qcom/a630_gmu.bin",
        "lib/firmware/qcom/a630_sqe.fw",
    }
    found: dict[str, bytes] = {}
    pos = 0
    while pos + 110 <= len(ram) and ram[pos:pos + 6] == b"070701":
        fields = [int(ram[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        fsz, nsz = fields[6], fields[11]
        nstart = pos + 110
        name = ram[nstart:nstart + nsz - 1].decode(errors="replace")
        if name == "TRAILER!!!":
            break
        dstart = (nstart + nsz + 3) & ~3
        if name in wanted:
            found[name] = ram[dstart:dstart + fsz]
        pos = (dstart + fsz + 3) & ~3
    if "bin/busybox" not in found:
        raise ValueError("bin/busybox not found in reference boot image")
    return found


def append_newc(
    out: bytearray,
    name: str,
    mode: int,
    data: bytes,
    inode: int,
    major: int = 0,
    minor: int = 0,
) -> None:
    encoded = name.encode() + b"\0"
    fields = (
        inode,
        mode,
        0,
        0,
        2 if stat.S_ISDIR(mode) else 1,
        0,
        len(data),
        0,
        0,
        major,
        minor,
        len(encoded),
        0,
    )
    out += b"070701" + b"".join(f"{v:08x}".encode() for v in fields)
    out += encoded
    out += b"\0" * (-len(out) % 4)
    out += data
    out += b"\0" * (-len(out) % 4)


def build_ramdisk(
    busybox: bytes,
    fw_files: dict[str, bytes],
    init_script: str,
    stress_bin: Path | None,
) -> bytes:
    entries: dict[str, tuple[int, bytes, int, int]] = {}

    def add(name: str, mode: int, data: bytes = b"", major: int = 0, minor: int = 0) -> None:
        parent = Path(name).parent
        while str(parent) != ".":
            entries.setdefault(parent.as_posix(), (stat.S_IFDIR | 0o755, b"", 0, 0))
            parent = parent.parent
        entries[name] = (mode, data, major, minor)

    for d in ("bin", "sbin", "usr/bin", "usr/sbin", "dev", "proc", "sys", "run", "tmp"):
        add(d, stat.S_IFDIR | 0o755)
    add("bin/busybox", stat.S_IFREG | 0o755, busybox)
    add("bin/sh", stat.S_IFLNK | 0o777, b"busybox")
    add("init", stat.S_IFREG | 0o755, init_script.encode())

    if stress_bin is not None:
        add("bin/polaris-stress", stat.S_IFREG | 0o755, stress_bin.read_bytes())

    for rel, data in fw_files.items():
        add(rel, stat.S_IFREG | 0o644, data)

    for name, major, minor in (("console", 5, 1), ("null", 1, 3), ("tty", 5, 0)):
        add("dev/" + name, stat.S_IFCHR | 0o600, b"", major, minor)

    archive = bytearray()
    for inode, (name, (mode, data, major, minor)) in enumerate(sorted(entries.items()), 1):
        append_newc(archive, name, mode, data, inode, major, minor)
    append_newc(archive, "TRAILER!!!", 0, b"", len(entries) + 1)
    return gzip.compress(bytes(archive), compresslevel=9, mtime=0)


def pack_boot_v0(payload: bytes, ramdisk: bytes, cmdline: str, os_version: int = 0) -> bytes:
    page_size = 4096
    kernel_addr = 0x00008000
    ramdisk_addr = 0x01000000
    second_addr = 0x00000000
    tags_addr = 0x00000100
    header_version = 0

    cmdline_bytes = cmdline.encode("ascii")
    if len(cmdline_bytes) >= 512:
        raise ValueError(f"cmdline too long ({len(cmdline_bytes)} >= 512)")

    sha = hashlib.sha1()
    for part in (payload, ramdisk, b""):
        sha.update(part)
        sha.update(struct.pack("<I", len(part)))
    boot_id = sha.digest() + b"\0" * 12

    header = bytearray(page_size)
    struct.pack_into(
        "<8s10I16s512s32s",
        header,
        0,
        b"ANDROID!",
        len(payload),
        kernel_addr,
        len(ramdisk),
        ramdisk_addr,
        0,
        second_addr,
        tags_addr,
        page_size,
        header_version,
        os_version,
        b"".ljust(16, b"\0"),
        cmdline_bytes.ljust(512, b"\0"),
        boot_id,
    )

    out = bytearray()
    out += header
    out += payload
    out += b"\0" * (-len(out) % page_size)
    out += ramdisk
    out += b"\0" * (-len(out) % page_size)
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, required=True, help="Path to Image.gz")
    parser.add_argument("--dtb", type=Path, required=True, help="Path to sdm845-xiaomi-polaris.dtb")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ref-boot", type=Path, help="Reference boot v0 image providing busybox and GPU fw")
    group.add_argument("--busybox", type=Path, help="Path to static ARM64 busybox binary")
    parser.add_argument("--output", type=Path, required=True, help="Output Android boot v0 image path")
    parser.add_argument("--stress-bin", type=Path, default=None, help="Optional static ARM64 polaris-stress binary")
    parser.add_argument("--usb-ip", default="192.168.72.2/24", help="Phone usb0 IPv4 CIDR (default: 192.168.72.2/24)")
    parser.add_argument("--extra-cmdline", default="", help="Extra kernel command-line arguments")
    args = parser.parse_args()

    fw_files: dict[str, bytes] = {}
    if args.ref_boot:
        ref_files = extract_ref_files(args.ref_boot.read_bytes())
        busybox = ref_files.pop("bin/busybox")
        fw_files = ref_files
    else:
        busybox = args.busybox.read_bytes()

    ip_only = args.usb_ip.split("/")[0]
    prefix = ".".join(ip_only.split(".")[:3])
    init_script = build_init_script(
        usb_ip=args.usb_ip,
        usb_ip_bare=ip_only,
        usb_cidr_net=f"{prefix}.0/24",
        dhcp_start=f"{prefix}.10",
        dhcp_end=f"{prefix}.20",
    )

    cmdline = DEFAULT_CMDLINE
    if args.extra_cmdline.strip():
        cmdline = f"{cmdline} {args.extra_cmdline.strip()}"

    payload = args.image.read_bytes() + args.dtb.read_bytes()
    ramdisk = build_ramdisk(busybox, fw_files, init_script, args.stress_bin)
    boot_img = pack_boot_v0(payload, ramdisk, cmdline)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(boot_img)
    digest = hashlib.sha256(boot_img).hexdigest()
    print(f"Wrote {args.output} ({len(boot_img)} bytes, SHA-256: {digest})")
    print(f"Embedded firmware: {sorted(fw_files.keys()) or 'none'}")
    print(f"Cmdline: {cmdline}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
