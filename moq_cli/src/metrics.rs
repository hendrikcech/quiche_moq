use std::fs::{File, OpenOptions};
use std::io::Write;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

static OUTPUT: OnceLock<Option<Mutex<File>>> = OnceLock::new();

pub(crate) fn monotonic_us() -> Option<u64> {
    let mut time = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    (unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut time) } == 0)
        .then(|| time.tv_sec as u64 * 1_000_000 + time.tv_nsec as u64 / 1000)
}

pub(crate) fn enabled() -> bool {
    let output = OUTPUT.get_or_init(|| {
        let path = std::env::var_os("MOQ_METRICS")?;
        let path = std::path::Path::new(&path);
        if !path.is_absolute() {
            eprintln!("MOQ_METRICS must be an absolute path: {}", path.display());
            return None;
        }
        match OpenOptions::new().create(true).append(true).open(path) {
            Ok(file) => Some(Mutex::new(file)),
            Err(e) => { eprintln!("MOQ_METRICS {}: {e}", path.display()); None }
        }
    });
    output.is_some()
}

pub(crate) fn emit(make: impl FnOnce() -> serde_json::Value) {
    if !enabled() { return; }
    let output = OUTPUT.get().unwrap().as_ref().unwrap();
    let mut value = make();
    value["observed_us"] = (SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_micros() as u64).into();
    let result = output.lock().unwrap().write_all(format!("{value}\n").as_bytes());
    if let Err(e) = result { eprintln!("MOQ_METRICS write: {e}"); }
}
