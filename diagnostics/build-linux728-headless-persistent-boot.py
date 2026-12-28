#!/usr/bin/env python3
"""Pack a persistent headless Android boot v0 image for Mi MIX 2S (polaris) Linux 7.2.8.

Switches root to ext4 on PARTNAME=userdata (validating /etc/polaris-headless-rootfs
and systemd before switch_root), falling back to a USB ConfigFS ACM+ECM rescue
shell only if mounting or validating the persistent rootfs fails.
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
    "irqchip.gicv3_pseudo_nmi=1 panic=5 rdinit=/init"
)

INIT_SCRIPT = r"""#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
/bin/busybox mkdir -p /dev/pts /run /tmp /sys/kernel/config /sys/fs/pstore /newroot
/bin/busybox mount -t devpts devpts /dev/pts
/bin/busybox mount -t tmpfs tmpfs /run
/bin/busybox mount -t tmpfs tmpfs /tmp
/bin/busybox mount -t pstore pstore /sys/fs/pstore 2>/dev/null || true
/bin/busybox --install -s /bin

exec >>/run/init.log 2>&1
echo "POLARIS 7.2.8-headless: persistent boot init"
uname -a

find_userdata() {
    for ev in /sys/class/block/*/uevent; do
        [ -r "$ev" ] || continue
        grep -q '^PARTNAME=userdata$' "$ev" || continue
        b=${ev%/uevent}
        echo "/dev/${b##*/}"
        return 0
    done
    return 1
}

try_switch_root() {
    dev=""
    i=0
    while [ "$i" -lt 20 ]; do
        dev=$(find_userdata || true)
        [ -n "$dev" ] && [ -b "$dev" ] && break
        sleep 1
        i=$((i + 1))
    done
    [ -n "$dev" ] && [ -b "$dev" ] || { echo "FAIL: userdata not found"; return 1; }
    echo "Mounting $dev read-write at /newroot"
    mount -t ext4 -o rw,noatime "$dev" /newroot || { echo "FAIL: mount $dev"; return 1; }
    [ -r /newroot/etc/polaris-headless-rootfs ] || { echo "FAIL: missing /etc/polaris-headless-rootfs"; umount /newroot; return 1; }
    [ -x /newroot/usr/lib/systemd/systemd ] || [ -x /newroot/lib/systemd/systemd ] || { echo "FAIL: missing systemd"; umount /newroot; return 1; }
    [ -e /newroot/sbin/init ] || { echo "FAIL: missing /sbin/init"; umount /newroot; return 1; }
    mkdir -p /newroot/dev /newroot/proc /newroot/sys /newroot/run /newroot/tmp
    mount --move /dev /newroot/dev || return 1
    mount --move /proc /newroot/proc || return 1
    mount --move /sys /newroot/sys || return 1
    mount --move /run /newroot/run || return 1
    mount --move /tmp /newroot/tmp || return 1
    exec /bin/busybox switch_root /newroot /sbin/init
}

try_switch_root

# Rescue fallback ONLY if persistent root failed to mount or validate.
echo "ENTERING RESCUE SHELL (ACM+ECM)"
mount -t configfs configfs /sys/kernel/config 2>/dev/null || true
g=/sys/kernel/config/usb_gadget/polaris_rescue
mkdir -p "$g/strings/0x409" "$g/configs/c.1/strings/0x409" "$g/functions/acm.usb0" "$g/functions/ecm.usb0"
echo 0x0525 >"$g/idVendor"
echo 0xa4a7 >"$g/idProduct"
echo 0xEF >"$g/bDeviceClass"
echo 0x02 >"$g/bDeviceSubClass"
echo 0x01 >"$g/bDeviceProtocol"
echo polaris-rescue >"$g/strings/0x409/serialnumber"
echo 'Polaris Rescue' >"$g/strings/0x409/manufacturer"
echo 'Linux 7.2.8 Rescue' >"$g/strings/0x409/product"
echo 'ACM+ECM' >"$g/configs/c.1/strings/0x409/configuration"
echo 1 >"$g/functions/acm.usb0/console" 2>/dev/null || true
echo 02:70:6f:6c:61:01 >"$g/functions/ecm.usb0/host_addr" 2>/dev/null || true
echo 02:70:6f:6c:61:02 >"$g/functions/ecm.usb0/dev_addr" 2>/dev/null || true
ln -sf "$g/functions/acm.usb0" "$g/configs/c.1/acm.usb0"
ln -sf "$g/functions/ecm.usb0" "$g/configs/c.1/ecm.usb0"
for c in /sys/class/udc/*; do
    [ -e "$c" ] || continue
    echo "${c##*/}" >"$g/UDC" && break
done
sleep 2
ifconfig usb0 192.168.72.2 netmask 255.255.255.0 up 2>/dev/null || true
while [ ! -c /dev/ttyGS0 ]; do sleep 1; done
while :; do
    setsid -c /bin/sh -i </dev/ttyGS0 >/dev/ttyGS0 2>&1
    sleep 1
done
"""

GPU_FW_ENTRIES = (
    ("lib/firmware/qcom/a630_gmu.bin", "a630_gmu.bin"),
    ("lib/firmware/qcom/a630_sqe.fw", "a630_sqe.fw"),
    ("lib/firmware/qcom/sdm845/polaris/a630_zap.mbn", "a630_zap.mbn"),
)


def align(n: int, p: int) -> int:
    return (n + p - 1) // p * p


def iter_cpio_newc(ram: bytes):
    pos = 0
    while pos + 110 <= len(ram):
        if ram[pos:pos + 6] != b"070701":
            raise ValueError(f"Bad CPIO magic at offset {pos}: {ram[pos:pos + 6]!r}")
        fields = [int(ram[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        fsz, nsz = fields[6], fields[11]
        nstart = pos + 110
        raw_name = ram[nstart:nstart + nsz]
        if len(raw_name) != nsz or not raw_name.endswith(b"\0"):
            raise ValueError(f"Malformed CPIO name at offset {pos}")
        nm = raw_name[:-1].decode("utf-8")
        dstart = (nstart + nsz + 3) & ~3
        dend = dstart + fsz
        if dend > len(ram):
            raise ValueError(f"Truncated CPIO entry {nm!r} at offset {pos}")
        yield nm, fields[1], ram[dstart:dend]
        pos = (dend + 3) & ~3
        if nm == "TRAILER!!!":
            return
    raise ValueError("Missing CPIO TRAILER!!!")


def extract_from_ref_boot(boot_bytes: bytes, wanted: set[str]) -> dict[str, bytes]:
    magic, ksz, _, rsz, _, ssz, _, _, psz, ver, _ = struct.unpack("<8s10I", boot_bytes[:48])
    if magic != b"ANDROID!" or ver != 0 or psz != 4096 or ssz != 0:
        raise ValueError(f"Unsupported Android boot header: magic={magic!r} ver={ver} psz={psz} ssz={ssz}")
    roff = psz + align(ksz, psz)
    ram = gzip.decompress(boot_bytes[roff:roff + rsz])
    found: dict[str, bytes] = {}
    for nm, _mode, data in iter_cpio_newc(ram):
        if nm in wanted:
            found[nm] = data
    return found


def append_newc(out: bytearray, name: str, mode: int, data: bytes, inode: int, major: int = 0, minor: int = 0) -> None:
    encoded = name.encode("utf-8") + b"\0"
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
    out += b"070701" + b"".join(f"{v:08x}".encode("ascii") for v in fields)
    out += encoded
    out += b"\0" * (-len(out) % 4)
    out += data
    out += b"\0" * (-len(out) % 4)


def verify_cpio(ramdisk_gz: bytes) -> int:
    ram = gzip.decompress(ramdisk_gz)
    seen: dict[str, int] = {}
    count = 0
    for nm, mode, _data in iter_cpio_newc(ram):
        count += 1
        seen[nm] = mode
    required_files = ("bin/busybox", "bin/sh", "init", "dev/console", "dev/null", "dev/tty", "TRAILER!!!")
    missing = [r for r in required_files if r not in seen]
    if missing:
        raise RuntimeError(f"CPIO self-check failed; missing entries: {missing}")
    if not stat.S_ISREG(seen["bin/busybox"]) or not stat.S_ISLNK(seen["bin/sh"]) or not stat.S_ISREG(seen["init"]):
        raise RuntimeError("CPIO self-check failed; unexpected entry types for busybox/sh/init")
    for dev in ("dev/console", "dev/null", "dev/tty"):
        if not stat.S_ISCHR(seen[dev]):
            raise RuntimeError(f"CPIO self-check failed; {dev} is not a char device")
    return count


def main() -> None:
    ap = argparse.ArgumentParser(description="Pack persistent headless Android boot v0 image for polaris 7.2.8.")
    ap.add_argument("--image", required=True, type=Path, help="Path to kernel Image.gz")
    ap.add_argument("--dtb", required=True, type=Path, help="Path to sdm845-xiaomi-polaris.dtb")
    ap.add_argument("--ref-boot", required=True, type=Path, help="Reference Android boot v0 image containing bin/busybox")
    ap.add_argument("--firmware-dir", type=Path, default=None, help="Optional dir with a630_gmu.bin, a630_sqe.fw, a630_zap.mbn")
    ap.add_argument("--output", required=True, type=Path, help="Output boot image path")
    ap.add_argument("--cmdline", default=DEFAULT_CMDLINE, help="Kernel command line")
    args = ap.parse_args()

    wanted = {"bin/busybox"}
    if args.firmware_dir is None:
        wanted.update(dst for dst, _ in GPU_FW_ENTRIES)
    extracted = extract_from_ref_boot(args.ref_boot.read_bytes(), wanted)
    if "bin/busybox" not in extracted:
        raise RuntimeError(f"bin/busybox missing in {args.ref_boot}")

    entries: dict[str, tuple[int, bytes, int, int]] = {}

    def add(name: str, mode: int, data: bytes = b"", major: int = 0, minor: int = 0) -> None:
        parent = Path(name).parent
        while str(parent) != ".":
            entries.setdefault(parent.as_posix(), (stat.S_IFDIR | 0o755, b"", 0, 0))
            parent = parent.parent
        entries[name] = (mode, data, major, minor)

    for d in ("bin", "sbin", "usr/bin", "usr/sbin", "dev", "proc", "sys", "run", "tmp", "newroot"):
        add(d, stat.S_IFDIR | 0o755)
    add("bin/busybox", stat.S_IFREG | 0o755, extracted["bin/busybox"])
    add("bin/sh", stat.S_IFLNK | 0o777, b"busybox")
    add("init", stat.S_IFREG | 0o755, INIT_SCRIPT.encode("utf-8"))

    for dst, fname in GPU_FW_ENTRIES:
        if args.firmware_dir is not None:
            fw_path = args.firmware_dir / fname
            if not fw_path.is_file():
                raise FileNotFoundError(f"Missing GPU firmware: {fw_path}")
            fw_bytes = fw_path.read_bytes()
        else:
            if dst not in extracted:
                raise RuntimeError(f"Missing {dst} in reference boot image and no --firmware-dir supplied")
            fw_bytes = extracted[dst]
        add(dst, stat.S_IFREG | 0o644, fw_bytes)

    for nm, maj, mn in (("console", 5, 1), ("null", 1, 3), ("tty", 5, 0)):
        add("dev/" + nm, stat.S_IFCHR | 0o600, b"", maj, mn)

    arc = bytearray()
    for inode, (nm, (mode, data, maj, mn)) in enumerate(sorted(entries.items()), 1):
        append_newc(arc, nm, mode, data, inode, maj, mn)
    append_newc(arc, "TRAILER!!!", 0, b"", len(entries) + 1)
    ramdisk = gzip.compress(bytes(arc), compresslevel=9, mtime=0)
    entry_count = verify_cpio(ramdisk)

    payload = args.image.read_bytes() + args.dtb.read_bytes()
    cmdline_bytes = args.cmdline.encode("ascii")
    if len(cmdline_bytes) >= 512:
        raise ValueError(f"cmdline too long ({len(cmdline_bytes)} >= 512)")

    page_size = 4096
    sha = hashlib.sha1()
    for part in (payload, ramdisk, b""):
        sha.update(part)
        sha.update(struct.pack("<I", len(part)))
    boot_id = sha.digest() + b"\0" * 12

    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s10I16s512s32s",
        hdr,
        0,
        b"ANDROID!",
        len(payload),
        0x8000,
        len(ramdisk),
        0x01000000,
        0,
        0,
        0x100,
        page_size,
        0,
        0,
        b"".ljust(16, b"\0"),
        cmdline_bytes.ljust(512, b"\0"),
        boot_id,
    )
    img = bytes(hdr) + payload + b"\0" * (-len(payload) % page_size) + ramdisk + b"\0" * (-len(ramdisk) % page_size)
    if len(img) >= 64 * 1024 * 1024:
        raise RuntimeError(f"boot image too big for 64 MiB boot partition: {len(img)}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(img)
    print(f"BOOT_IMG_OK {args.output} size={len(img)}B cpio_entries={entry_count} sha256={hashlib.sha256(img).hexdigest()}")


if __name__ == "__main__":
    main()
