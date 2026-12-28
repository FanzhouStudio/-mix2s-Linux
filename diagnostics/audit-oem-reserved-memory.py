#!/usr/bin/env python3
"""Audit SDM845 / Xiaomi Mi MIX 2S (polaris) reserved-memory against OEM holes.

Checks sdm845.dtsi + sdm845-xiaomi-polaris.dts (and optionally a live or saved
OEM /proc/iomem dump) for the three OEM no-map regions missing from upstream
7.2.8 as well as the OEM persistent ramoops@b0000000 (4 MiB) region.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

REQUIRED_OEM_REGIONS = [
    ("xbl_region extra (OEM 0x85d00000, 2 MiB)", 0x85D00000, 0x85E00000),
    ("removed_region extra (OEM ends 0x8a900000)", 0x88F00000, 0x8A900000),
    ("ramdump_fb_region (OEM 0xaf000000, 16 MiB)", 0xAF000000, 0xB0000000),
    ("ramoops (OEM 0xb0000000, 4 MiB)", 0xB0000000, 0xB0400000),
]


def extract_block(text: str, start_pattern: str) -> str | None:
    match = re.search(start_pattern, text)
    if not match:
        return None
    depth = 0
    started = False
    for idx in range(match.start(), len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
            started = True
        elif ch == "}":
            depth -= 1
            if started and depth == 0:
                return text[match.start():idx + 1]
    return text[match.start():]


def parse_reserved_ranges(block: str, source: str) -> list[tuple[int, int, str, str, bool]]:
    ranges: list[tuple[int, int, str, str, bool]] = []
    depth = 0
    cur_name: str | None = None
    cur_reg: tuple[int, int] | None = None
    cur_nomap = False

    def flush() -> None:
        if cur_name and cur_reg:
            ranges.append((cur_reg[0], cur_reg[1], cur_name, source, cur_nomap))

    for raw in block.splitlines():
        line = re.sub(r"/\*.*?\*/", "", raw).strip()
        if not line:
            continue
        m_open = re.match(r"^([a-zA-Z0-9_,:@-]+)\s*(?::\s*([a-zA-Z0-9_,:@-]+)\s*)?\{", line)
        if m_open:
            depth += 1
            if depth == 2:
                cur_name = m_open.group(2) or m_open.group(1)
                cur_reg = None
                cur_nomap = False
            continue
        if depth == 2 and cur_name:
            m_reg = re.search(r"\breg\s*=\s*<([^>]+)>", line)
            if m_reg:
                vals = [int(x, 0) for x in m_reg.group(1).split()]
                if len(vals) == 4:
                    addr = (vals[0] << 32) | vals[1]
                    size = (vals[2] << 32) | vals[3]
                    cur_reg = (addr, addr + size)
            if re.search(r"\bno-map\s*;", line):
                cur_nomap = True
        if "}" in line:
            if depth == 2:
                flush()
                cur_name = None
                cur_reg = None
                cur_nomap = False
            depth -= line.count("}")
    return ranges


def merge_ranges(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def is_covered(target: tuple[int, int], merged: list[tuple[int, int]]) -> bool:
    ts, te = target
    return any(ms <= ts and me >= te for ms, me in merged)


def parse_iomem_ram(path: Path) -> list[tuple[int, int]]:
    ram: list[tuple[int, int]] = []
    for line in path.read_text(errors="replace").splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]+)-([0-9a-fA-F]+)\s*:\s*System RAM\s*$", line)
        if m:
            ram.append((int(m.group(1), 16), int(m.group(2), 16) + 1))
    return ram


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--kernel-src",
        type=Path,
        default=Path("../src/linux-7.2.8"),
        help="Path to unpacked Linux kernel source tree (default: ../src/linux-7.2.8)",
    )
    parser.add_argument(
        "--oem-iomem",
        type=Path,
        default=None,
        help="Optional path to OEM /proc/iomem dump to cross-check System RAM holes",
    )
    args = parser.parse_args()

    dts_dir = args.kernel_src / "arch/arm64/boot/dts/qcom"
    sdm845 = dts_dir / "sdm845.dtsi"
    polaris = dts_dir / "sdm845-xiaomi-polaris.dts"
    if not sdm845.is_file() or not polaris.is_file():
        parser.error(f"DTS files not found under {dts_dir}")

    all_nodes: list[tuple[int, int, str, str, bool]] = []
    for path in (sdm845, polaris):
        blk = extract_block(path.read_text(), r"reserved-memory\s*\{")
        if blk:
            all_nodes.extend(parse_reserved_ranges(blk, path.name))

    print(f"=== RESERVED-MEMORY NODES ({args.kernel_src}) ===")
    for start, end, name, source, nomap in sorted(all_nodes):
        size_mib = (end - start) / (1024 * 1024)
        flag = "no-map" if nomap else "mapped"
        print(f"  0x{start:09x}-0x{end:09x} ({size_mib:6.2f} MiB) [{flag:6s}] {source}:{name}")

    merged_all = merge_ranges([(s, e) for s, e, _, _, _ in all_nodes])
    merged_nomap = merge_ranges([(s, e) for s, e, _, _, nm in all_nodes if nm])

    print("\n=== OEM HOLE COVERAGE CHECK ===")
    missing = 0
    for label, start, end in REQUIRED_OEM_REGIONS:
        need_nomap = "ramoops" not in label
        covered = is_covered((start, end), merged_nomap if need_nomap else merged_all)
        status = "OK" if covered else "MISSING"
        if not covered:
            missing += 1
        print(
            f"  [{status:7s}] 0x{start:09x}-0x{end:09x} "
            f"({(end - start) / (1024 * 1024):5.1f} MiB) {label}"
        )

    if args.oem_iomem:
        print(f"\n=== OEM IOMEM CHECK ({args.oem_iomem}) ===")
        oem_ram = parse_iomem_ram(args.oem_iomem)
        for start, end in oem_ram:
            print(f"  OEM System RAM: 0x{start:09x}-0x{end:09x} ({(end - start) / (1024 * 1024):7.2f} MiB)")
        for label, start, end in REQUIRED_OEM_REGIONS:
            in_ram = any(not (end <= rs or start >= re_) for rs, re_ in oem_ram)
            print(f"  OEM RAM overlap for 0x{start:09x}-0x{end:09x}: {'YES' if in_ram else 'NO'} ({label})")

    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
