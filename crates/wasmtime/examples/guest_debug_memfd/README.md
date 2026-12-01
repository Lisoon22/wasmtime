# Full-image memfd mappings for guest debugging

Can stores share the clean pages of an in-memory compilation while keeping a full, privately patchable code image per store? This Linux experiment uses the public APIs from Wasmtime commit `b738a89287bb78e51c06ac9624014bbda3c1429f`, the base used for [#15474](https://github.com/bytecodealliance/wasmtime/pull/15474). The only manifest addition registers the example. All three cases use the upstream runtime.

- **memory** uses `Module::new` to compile the module in memory.
- **disk** precompiles the same Wasm, writes the artifact to an unnamed regular file on the selected filesystem, and calls `Module::deserialize_open_file`. The loader sees the freshly written file in the page cache.
- **memfd** precompiles the same Wasm, writes the artifact once to a Linux memfd, seals writes, growth, shrinkage and further seal changes, and passes the file to the same loader. Each store maps the complete image privately. All offsets are preserved.

## Measurements

Medians from 12 fresh processes per case on Linux x86-64 6.18.64, 4 KiB pages, ext4 disk control, Rust 1.100.0, Cargo release profile. The module has a 1 MiB active data segment and one function. The compiled image was 2,111,584 bytes. All 72 processes passed the breakpoint isolation check. [Raw observations](results.csv)

| Backing | Stores | Module setup (µs) | Create + write + seal¹ (µs) | PSS added at registration (KiB) | PSS added at first breakpoint (KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| In memory | 1 | 1,783.5 | — | 2,064 | 0 |
| Disk | 1 | 2,345.5 | 328.5 | 0 | 4 |
| Memfd | 1 | 2,032 | 360.5 | 0 | 4 |
| In memory | 32 | 1,799 | — | 66,048 | 0 |
| Disk | 32 | 2,198.5 | 327 | 0 | 4 |
| Memfd | 32 | 2,294.5 | 331 | 42 | 4 |

¹ This is part of module setup. Only the memfd is sealed. Setup includes compilation and loading, starting from the same parsed Wasm. Each file-backed path writes the serialized image once before loading it. File allocation from `st_blocks` was 2,113,536 bytes once per artifact. PSS covers resident process mappings. System-wide file-cache usage and transient peaks require separate measurements.

The parent samples `/proc/PID/smaps_rollup` and `/proc/PID/smaps` while the child waits at each phase. Empty stores exist before registration. One store then sets one breakpoint, before guest execution. All file-backed trials had one executable private mapping for the engine plus one per registered store. Those mappings had zero anonymous KiB immediately after registration. After patching, exactly one mapping acquired 4 KiB of anonymous memory. The 32-store memfd registration PSS deltas ranged from 0 to 100 KiB across the 12 trials.

The CSV also records the change in `Private_Clean + Private_Dirty`. That value can be negative when another mapping causes a file page to be reclassified as shared. For the per-artifact check, the driver selects executable private VMAs by the engine image's device and inode, then reads their `Anonymous` counters to identify pages copied on write.

After the final memory sample, a second store calls the function with zero breakpoint hits. The patched store calls it and gets one hit. The second store calls it again after the patched store is dropped. All calls must return 42. For the one-store measurement, this witness store is created after sampling.

## Reproduce

From the repository root on Linux with Python 3.10+ and readable child `/proc/PID/smaps`, run the following. Choose a directory on a regular filesystem for the disk control. The default below uses the checkout's filesystem.

```sh
cargo build --locked --release -p wasmtime --no-default-features \
  --features cranelift,debug,wat,debug-builtins --example guest_debug_memfd
python3 crates/wasmtime/examples/guest_debug_memfd/run.py \
  "${CARGO_TARGET_DIR:-target}/release/examples/guest_debug_memfd" \
  --disk-dir "$PWD" --rounds 12 > /tmp/wasmtime-guest-debug-memfd.csv
```

The driver rotates the order of the six cases. Every case occupies each slot twice in 12 rounds. The proof of concept covers one Linux workload and one breakpoint. A runtime integration would still need a decision on when to create the backing and how to handle hosts where executable memfds are unavailable.
