use memfd::{FileSeal, MemfdOptions};
use std::io::{self, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::{Duration, Instant};
use wasmtime::{
    Config, DebugEvent, DebugHandler, Engine, Instance, Module, ModulePC, Store, StoreContextMut,
};

struct Prepared {
    module: Module,
    backing_bytes: u64,
    write: Duration,
    load: Duration,
}

/// The only serialized input is produced by this process's own engine.
fn prepare(
    engine: &Engine,
    wasm: &[u8],
    backing: &str,
    disk_dir: &Path,
) -> wasmtime::Result<Prepared> {
    if backing == "memory" {
        return Ok(Prepared {
            module: Module::new(engine, wasm)?,
            backing_bytes: 0,
            write: Duration::ZERO,
            load: Duration::ZERO,
        });
    }

    let image = engine.precompile_module(wasm)?;
    let start = Instant::now();
    let file = match backing {
        "disk" => {
            let mut file = tempfile::tempfile_in(disk_dir)?;
            file.write_all(&image)?;
            file
        }
        "memfd" => {
            let fd = MemfdOptions::new()
                .allow_sealing(true)
                .create("wasmtime-guest-debug")?;
            fd.as_file().write_all(&image)?;
            fd.add_seals([
                &FileSeal::SealGrow,
                &FileSeal::SealShrink,
                &FileSeal::SealWrite,
                &FileSeal::SealSeal,
            ])?;
            fd.into_file()
        }
        _ => return Err(io::Error::other("expected memory, disk, or memfd").into()),
    };
    let write = start.elapsed();
    let backing_bytes = file.metadata()?.blocks() * 512;
    drop(image);

    let start = Instant::now();
    // SAFETY: this engine just compiled the bytes. The temporary file is private
    // and its only handle is moved here. The memfd is also sealed before loading.
    let module = unsafe { Module::deserialize_open_file(engine, file)? };
    Ok(Prepared {
        module,
        backing_bytes,
        write,
        load: start.elapsed(),
    })
}

// The parent reads /proc for this process between phases. Do not execute guest
// code or instantiate any linear memories before the last sample.
fn checkpoint(phase: &str, elapsed: Duration) -> io::Result<()> {
    println!("{phase} {}", elapsed.as_micros());
    io::stdout().flush()?;
    let mut reply = String::new();
    io::stdin().read_line(&mut reply)?;
    if reply.trim_end() != "next" {
        return Err(io::Error::other("expected acknowledgement from run.py"));
    }
    Ok(())
}

#[derive(Clone)]
struct CountBreakpoints;

impl DebugHandler for CountBreakpoints {
    type Data = usize;

    async fn handle(&self, mut store: StoreContextMut<'_, usize>, event: DebugEvent<'_>) {
        if matches!(event, DebugEvent::Breakpoint) {
            *store.data_mut() += 1;
        }
    }
}

fn new_store(engine: &Engine) -> Store<usize> {
    let mut store = Store::new(engine, 0);
    store.set_debug_handler(CountBreakpoints);
    store
}

async fn answer(
    store: &mut Store<usize>,
    module: &Module,
) -> wasmtime::Result<wasmtime::TypedFunc<(), i32>> {
    Instance::new_async(&mut *store, module, &[])
        .await?
        .get_typed_func(&mut *store, "answer")
}

pub(super) async fn run() -> wasmtime::Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [backing, count, disk_dir] = args.as_slice() else {
        return Err(io::Error::other("use run.py to drive this experiment").into());
    };
    let count: usize = count.parse().map_err(io::Error::other)?;
    if count == 0 {
        return Err(io::Error::other("store count must be positive").into());
    }
    let engine = Engine::new(Config::new().guest_debug(true))?;
    let wat = format!(
        r#"(module (memory 32) (data (i32.const 0) "{}")
             (func (export "answer") (result i32) i32.const 42))"#,
        "A".repeat(1 << 20)
    );
    let wasm = wat::parse_str(&wat)?;
    drop(wat);
    checkpoint("start", Duration::ZERO)?;

    let start = Instant::now();
    let Prepared {
        module,
        backing_bytes,
        write,
        load,
    } = prepare(&engine, &wasm, backing, Path::new(disk_dir))?;
    let setup = start.elapsed();
    drop(wasm);
    let image = module.image_range();
    let size = image.end.addr() - image.start.addr();
    println!(
        "module {:x} {size} {backing_bytes} {} {} {}",
        image.start.addr(),
        setup.as_micros(),
        write.as_micros(),
        load.as_micros()
    );
    let mut stores: Vec<_> = (0..count).map(|_| new_store(&engine)).collect();
    checkpoint("ready", Duration::ZERO)?;

    let start = Instant::now();
    for store in &mut stores {
        store.debug_register_module(&module)?;
    }
    checkpoint("registered", start.elapsed())?;

    let start = Instant::now();
    stores[0].edit_breakpoints(|state| state.add_breakpoint(&module, ModulePC::new(0)))?;
    checkpoint("patched", start.elapsed())?;

    let mut first = stores.swap_remove(0);
    // For N=1 the independent witness is created only after the final sample.
    let mut other = stores.pop().unwrap_or_else(|| new_store(&engine));
    let f = answer(&mut first, &module).await?;
    let g = answer(&mut other, &module).await?;
    assert_eq!(g.call_async(&mut other, ()).await?, 42);
    assert_eq!(*other.data(), 0);
    assert_eq!(f.call_async(&mut first, ()).await?, 42);
    assert_eq!(*first.data(), 1);
    drop(first);
    assert_eq!(g.call_async(&mut other, ()).await?, 42);
    assert_eq!(*other.data(), 0);
    println!("isolation-ok");
    Ok(())
}
