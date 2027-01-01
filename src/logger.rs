use serde_json::{Value, json};
use std::{
    fs::OpenOptions,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
        mpsc,
    },
};

// Separate from the byte budget for undelivered events. Disk congestion
// must not make a network decision miss its deadline.
const CAPACITY: usize = 256;

enum Entry {
    Record(Value),
    #[cfg(test)]
    Flush(mpsc::Sender<()>),
}

#[derive(Clone)]
pub struct Logger {
    tx: mpsc::SyncSender<Entry>,
    dropped: Arc<AtomicUsize>,
}
impl Logger {
    pub fn new(path: PathBuf) -> io::Result<Self> {
        let (tx, rx) = mpsc::sync_channel(CAPACITY);
        let dropped = Arc::new(AtomicUsize::new(0));
        let lost = dropped.clone();
        std::thread::Builder::new()
            .name("hook-log".into())
            .spawn(move || {
                for entry in rx {
                    match entry {
                        Entry::Record(record) => append(&path, record),
                        #[cfg(test)]
                        Entry::Flush(done) => {
                            let _ = done.send(());
                        }
                    }
                    let count = lost.swap(0, Ordering::Relaxed);
                    if count > 0 {
                        let summary = json!({
                            "phase": "logger",
                            "time_ms": crate::context::now_ms(),
                            "dropped": count
                        });
                        append(&path, summary);
                    }
                }
            })?;
        Ok(Self { tx, dropped })
    }

    pub fn write(&self, mut record: Value) {
        record["time_ms"] = crate::context::now_ms().into();
        if self.tx.try_send(Entry::Record(record)).is_err() {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    #[cfg(test)]
    pub fn flush(&self) {
        let (tx, rx) = mpsc::channel();
        self.tx.send(Entry::Flush(tx)).unwrap();
        rx.recv_timeout(std::time::Duration::from_secs(3)).unwrap();
    }
}

fn append(path: &Path, record: Value) {
    if let Err(err) = write_line(path, record) {
        eprintln!("maxloreserver: failed to write app log ({:?})", err.kind());
    }
}

fn write_line(path: &Path, record: Value) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let mut line = serde_json::to_vec(&record)?;
    line.push(b'\n');
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)?
        .write_all(&line)
}
#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::{process::Command, sync::mpsc, time::Duration};

    #[test]
    fn blocked_sink_does_not_block_producer_and_counts_losses() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("app.log");
        assert!(
            Command::new("mkfifo")
                .arg(&path)
                .status()
                .unwrap()
                .success()
        );
        let log = Logger::new(path.clone()).unwrap();
        let (tx, rx) = mpsc::channel();
        let writer = log.clone();
        let producer = std::thread::spawn(move || {
            for id in 0..512 {
                writer.write(json!({"event":id}));
            }
            let _ = tx.send(());
        });
        let completed = rx.recv_timeout(Duration::from_secs(1));
        // Redirect subsequent opens to a regular file and release the first writer.
        let pipe = dir.path().join("pipe");
        std::fs::rename(&path, &pipe).unwrap();
        let _reader = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&pipe)
            .unwrap();
        producer.join().unwrap();
        assert!(completed.is_ok());
        log.flush();
        let records = std::fs::read_to_string(&path).unwrap();
        let mut written = 0;
        let mut dropped = 0;
        for line in records.lines() {
            let record: Value = serde_json::from_str(line).unwrap();
            if record["phase"] == "logger" {
                dropped += record["dropped"].as_u64().unwrap();
            } else {
                written += 1;
            }
        }
        // The first record may have reached the pipe before the rename.
        assert!((255..=256).contains(&dropped));
        assert!((511..=512).contains(&(written + dropped)));
    }
}
