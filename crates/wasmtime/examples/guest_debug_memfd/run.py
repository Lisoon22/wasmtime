#!/usr/bin/env python3
"""Measure Wasmtime registration and a first breakpoint in fresh Linux processes."""

import argparse
import csv
import itertools
from pathlib import Path
import re
import statistics
import subprocess
import sys
from typing import NamedTuple


MAP = re.compile(r"^([0-9a-f]+)-([0-9a-f]+) ([-rwxps]{4}) [0-9a-f]+ (\S+) (\d+)\s*(.*)$")


class Snapshot(NamedTuple):
    private_kib: int
    pss_kib: int
    rx_maps: int | None = None
    rx_anon_kib: int | None = None
    rx_maps_with_anon: int | None = None


def rollup(proc):
    counters = {}
    for line in (proc / "smaps_rollup").read_text().splitlines():
        if line.startswith(("Private_Clean:", "Private_Dirty:", "Pss:")):
            key, value, _unit = line.split()
            counters[key] = int(value)
    return counters["Private_Clean:"] + counters["Private_Dirty:"], counters["Pss:"]


def sample(proc, image_start, backing):
    private, pss = rollup(proc)
    # Discover the artifact's device/inode from the engine's own image.
    # Per-file counters below include only executable private VMAs of that inode.
    entries = []
    artifact = None
    for line in (proc / "smaps").read_text().splitlines():
        header = MAP.match(line)
        if header:
            begin, end, perms, device, inode, name = header.groups()
            entries.append([device, int(inode), perms, 0])
            if int(begin, 16) <= image_start < int(end, 16):
                artifact = device, int(inode), name
        elif line.startswith("Anonymous:"):
            entries[-1][3] = int(line.split()[1])
    if artifact is None:
        raise RuntimeError("engine image missing from /proc/pid/smaps")
    device, inode, name = artifact
    if backing == "memory":
        if inode:
            raise RuntimeError(f"expected an anonymous image, found {name!r}")
        return Snapshot(private, pss)
    if not inode or ("/memfd:wasmtime-guest-debug" in name) != (backing == "memfd"):
        raise RuntimeError(f"unexpected {backing} backing {name!r}")
    anon = [a for dev, ino, perms, a in entries if (dev, ino, perms) == (device, inode, "r-xp")]
    if not anon:
        raise RuntimeError(f"missing executable mappings for {name!r}")
    return Snapshot(private, pss, len(anon), sum(anon), sum(a > 0 for a in anon))


def trial(binary, disk_dir, backing, stores):
    with subprocess.Popen(
        [binary, backing, str(stores), disk_dir], text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as child:
        try:
            def read(tag, size):
                line = child.stdout.readline().strip().split()
                if len(line) != size or line[0] != tag:
                    raise RuntimeError(f"expected {tag}; received {line!r}")
                return line[1:]

            def resume():
                child.stdin.write("next\n")
                child.stdin.flush()

            proc = Path("/proc") / str(child.pid)
            read("start", 2)
            base_private, base_pss = rollup(proc)
            resume()
            addr, image_bytes, backing_bytes, setup, create, load = read("module", 7)

            def phase(name):
                (time_us,) = read(name, 2)
                metrics = sample(proc, int(addr, 16), backing)
                resume()
                return int(time_us), metrics

            _, ready = phase("ready")
            registration, registered = phase("registered")
            breakpoint, patched = phase("patched")
            read("isolation-ok", 1)
            if child.wait() != 0:
                raise RuntimeError("isolation check failed")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    code_cow_delta = None
    if backing != "memory":
        if registered.rx_maps != ready.rx_maps + stores or patched.rx_maps != registered.rx_maps:
            raise RuntimeError(f"unexpected executable mapping count: {ready}, {registered}, {patched}")
        code_cow_delta = patched.rx_anon_kib - registered.rx_anon_kib
    return dict(
        backing=backing, stores=stores, image_bytes=int(image_bytes), backing_bytes=int(backing_bytes),
        setup_us=int(setup), create_write_seal_us=int(create), load_file_us=int(load),
        setup_and_stores_private_kib=ready.private_kib - base_private,
        setup_and_stores_pss_kib=ready.pss_kib - base_pss,
        register_us=registration, breakpoint_us=breakpoint,
        register_private_kib=registered.private_kib - ready.private_kib,
        register_pss_kib=registered.pss_kib - ready.pss_kib,
        breakpoint_private_kib=patched.private_kib - registered.private_kib,
        breakpoint_pss_kib=patched.pss_kib - registered.pss_kib,
        artifact_rx_maps=registered.rx_maps, registered_rx_anon_kib=registered.rx_anon_kib,
        breakpoint_rx_anon_kib=code_cow_delta, patched_rx_maps_with_anon=patched.rx_maps_with_anon,
        isolation_ok=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, help="release build of the guest_debug_memfd example")
    parser.add_argument("--disk-dir", type=Path, default=Path.cwd(), help="directory on a regular filesystem")
    parser.add_argument("--rounds", type=int, default=12)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    binary = args.binary.resolve(strict=True)
    disk_dir = args.disk_dir.resolve(strict=True)
    cases = list(itertools.product(("memory", "disk", "memfd"), (1, 32)))
    rows = []
    writer = None
    for i in range(args.rounds):
        # Rotate the first case so each case runs in every position over six rounds.
        start = i % len(cases)
        for backing, stores in cases[start:] + cases[:start]:
            row = {"round": i + 1, **trial(binary, disk_dir, backing, stores)}
            if writer is None:
                writer = csv.DictWriter(sys.stdout, fieldnames=row, lineterminator="\n")
                writer.writeheader()
            writer.writerow(row)
            sys.stdout.flush()
            rows.append(row)
    for backing, stores in cases:
        group = [r for r in rows if (r["backing"], r["stores"]) == (backing, stores)]
        delta = statistics.median(r["register_private_kib"] for r in group)
        print(f"{backing:6} {stores:2} stores: median registration {delta:g} KiB", file=sys.stderr)


if __name__ == "__main__":
    main()
