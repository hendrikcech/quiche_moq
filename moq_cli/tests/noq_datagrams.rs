use std::{
    fs::{self, File},
    io::Write,
    net::SocketAddr,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

struct Node {
    child: Child,
    log: PathBuf,
}

impl Node {
    fn start(dir: &Path, name: &str, args: &[&str]) -> Self {
        let log = dir.join(name);
        let child = Command::new(env!("CARGO_BIN_EXE_moq"))
            .args(["--backend", "noq", "--setup-version", "18"])
            .args(args)
            .env("RUST_LOG", "info,moq_cli::cache_to_moq=debug")
            .env_remove("SSLKEYLOGFILE")
            .env_remove("QLOGDIR")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(File::create(&log).unwrap())
            .spawn()
            .unwrap();
        Self { child, log }
    }

    fn log(&self) -> String {
        String::from_utf8_lossy(&fs::read(&self.log).unwrap()).into_owned()
    }

    fn wait_for_log(&self, marker: &str) -> String {
        wait_for(|| {
            self.log()
                .lines()
                .find_map(|line| line.split_once(marker).map(|(_, rest)| rest.to_owned()))
        })
        .unwrap_or_else(|| panic!("timed out waiting for {marker:?}:\n{}", self.log()))
    }
}

impl Drop for Node {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn wait_for<T>(mut check: impl FnMut() -> Option<T>) -> Option<T> {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Some(value) = check() {
            return Some(value);
        }
        if Instant::now() >= deadline {
            return None;
        }
        thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn object_datagrams_cross_a_noq_webtransport_relay() {
    let dir = tempfile::tempdir().unwrap();
    let dir = dir.path();
    let relay = Node::start(dir, "relay", &["--listen", "0", "--pub", "datagrams--*"]);
    let address: SocketAddr = relay.wait_for_log("listening on ").parse().unwrap();
    let url = format!("https://127.0.0.1:{}", address.port());
    let mut publisher = Node::start(
        dir,
        "publisher",
        &[
            "--connect",
            &url,
            "--noq-insecure",
            "--pub",
            "datagrams--lines#datagram",
            "--in",
            "datagrams--lines",
        ],
    );
    publisher.wait_for_log("accepted publish datagrams--lines");

    let output = dir.join("output");
    let subscriber = Node::start(
        dir,
        "subscriber",
        &[
            "--connect",
            &format!("{url}#upstream"),
            "--noq-insecure",
            "--sub",
            "datagrams--lines",
            "--out",
            &format!("datagrams--lines#file={}", output.display()),
        ],
    );
    subscriber.wait_for_log("accepted subscribe datagrams--lines");

    let mut input = publisher.child.stdin.take().unwrap();
    let mut oversized = [b'x'; 4096];
    *oversized.last_mut().unwrap() = b'\n';
    input.write_all(&oversized).unwrap();
    publisher.wait_for_log("dropped: Done");
    let expected = b"small enough for an object datagram\n";
    input.write_all(expected).unwrap();

    let received = wait_for(|| {
        fs::read(&output)
            .ok()
            .filter(|data| data.len() >= expected.len())
    })
    .unwrap_or_else(|| {
        panic!(
            "subscriber did not receive the object:\n{}\n{}\n{}",
            relay.log(),
            publisher.log(),
            subscriber.log(),
        )
    });
    // An object too large for a datagram must not be sent on a stream instead.
    assert_eq!(received, expected);
}
