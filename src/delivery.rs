use crate::{
    hook::{Failure, Reply, Target},
    static_routes,
    v1::InvokeRequest,
};
use serde_json::json;
use std::{
    collections::VecDeque,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};
use tokio::time::{Instant, sleep_until};

#[derive(Default)]
pub struct Budget(AtomicUsize);
impl Budget {
    fn reserve(&self, size: usize) -> Result<(), &'static str> {
        const LIMIT: usize = 256 * 1024;
        if size > LIMIT {
            return Err("oversize");
        }
        self.0
            .try_update(Ordering::Relaxed, Ordering::Relaxed, |used| {
                (used + size <= LIMIT).then_some(used + size)
            })
            .map(|_| ())
            .map_err(|_| "full")
    }
}
fn delay(attempt: u32) -> Duration {
    Duration::from_secs((1u64 << attempt.min(5)).min(30))
}

struct Pending {
    req: Arc<InvokeRequest>,
    size: usize,
    due: Instant,
}
pub struct Queue {
    pub target: Arc<Target>,
    budget: Arc<Budget>,
    pending: Mutex<VecDeque<Pending>>,
}
impl Queue {
    pub fn new(target: Arc<Target>, budget: Arc<Budget>) -> Self {
        Self {
            target,
            budget,
            pending: Mutex::default(),
        }
    }

    fn record(&self, req: &InvokeRequest, status: &str) -> serde_json::Value {
        json!({
            "phase": "post",
            "correlation_id": req.correlation_id,
            "event_id": req.event_id,
            "target": self.target.name,
            "status": status,
        })
    }

    async fn attempt(&self, req: &InvokeRequest, retry: bool) -> Option<Failure> {
        let outcome = self
            .target
            .send(req, Instant::now() + Duration::from_secs(5))
            .await;
        let status = match outcome {
            Ok(Reply::Confirmed) => "confirmed",
            Ok(Reply::Skipped) if !retry => return None,
            Ok(Reply::Skipped) => "no_longer_selected",
            Err(e) => return Some(e),
            _ => return Some(Failure::Retry("invalid_ack")),
        };
        self.target.logger.write(self.record(req, status));
        None
    }

    pub async fn first(self: Arc<Self>, req: Arc<InvokeRequest>) {
        let Some(error) = self.attempt(&req, false).await else {
            return;
        };
        let size = self.target.backend.size(&req);
        let mut list = self.pending.lock().unwrap();
        let start = list.is_empty();
        let status = if matches!(error, Failure::Permanent(_)) {
            "permanent"
        } else if let Err(reason) = self.budget.reserve(size) {
            reason
        } else {
            list.push_back(Pending {
                req: req.clone(),
                size,
                due: Instant::now() + delay(0),
            });
            "queued"
        };
        drop(list);
        let mut record = self.record(&req, status);
        record["reason"] = error.reason().into();
        record["payload"] = static_routes::body(&req);
        self.target.logger.write(record);
        if start && status == "queued" {
            tokio::spawn(self.drain());
        }
    }

    async fn drain(self: Arc<Self>) {
        loop {
            // Keep the head in the queue during I/O so only one worker owns a target.
            let (req, mut due) = {
                let list = self.pending.lock().unwrap();
                let head = list.front().unwrap();
                (head.req.clone(), head.due)
            };
            let mut n = 0u32;
            loop {
                sleep_until(due).await;
                let Some(error) = self.attempt(&req, true).await else {
                    break;
                };
                n = n.saturating_add(1);
                let permanent = matches!(error, Failure::Permanent(_));
                let mut record = self.record(&req, if permanent { "permanent" } else { "retry" });
                record["reason"] = error.reason().into();
                record["attempt"] = n.into();
                self.target.logger.write(record);
                if permanent {
                    break;
                }
                due = Instant::now() + delay(n);
            }
            let mut list = self.pending.lock().unwrap();
            let entry = list.pop_front().unwrap();
            self.budget.0.fetch_sub(entry.size, Ordering::Relaxed);
            if list.is_empty() {
                return;
            }
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shared_limit_includes_inflight_and_excludes_rejected_entries() {
        let b = Budget::default();
        assert_eq!(b.reserve(262145), Err("oversize"));
        b.reserve(262143).unwrap();
        assert_eq!(b.reserve(2), Err("full"));
        b.reserve(1).unwrap();
        assert_eq!(b.reserve(1), Err("full"));
        assert_eq!(b.0.load(Ordering::Relaxed), 262144);
        assert_eq!(Budget::default().0.load(Ordering::Relaxed), 0);
    }
    #[test]
    fn concurrent_reservations() {
        let budget = Arc::new(Budget::default());
        let threads: Vec<_> = (0..16)
            .map(|_| {
                let budget = budget.clone();
                std::thread::spawn(move || budget.reserve(65536).is_ok())
            })
            .collect();
        assert_eq!(
            threads
                .into_iter()
                .map(|t| t.join().unwrap())
                .filter(|ok| *ok)
                .count(),
            4
        );
    }
    #[test]
    fn capped_backoff() {
        for (i, seconds) in [1, 2, 4, 8, 16, 30, 30, 30].into_iter().enumerate() {
            assert_eq!(delay(i as u32), Duration::from_secs(seconds));
        }
    }
}

#[cfg(test)]
mod integration {
    use super::*;
    use crate::{
        hook::{Backend, Result},
        logger::Logger,
    };
    use tokio::task::yield_now;
    use tokio::time::{advance, timeout};

    struct Fake(Arc<Mutex<Vec<String>>>);
    #[async_trait::async_trait]
    impl Backend for Fake {
        fn size(&self, r: &InvokeRequest) -> usize {
            r.version as usize
        }
        async fn invoke(&self, r: &InvokeRequest, _: Instant) -> Result {
            let id = r.event_id.clone().unwrap();
            let n = {
                let mut calls = self.0.lock().unwrap();
                calls.push(id.clone());
                calls.iter().filter(|s| s == &&id).count()
            };
            match (id.as_str(), n) {
                ("direct", _) => Ok(Reply::Confirmed),
                (_, 1) => Err(Failure::Unavailable("lost_ack")),
                ("slow", 2) => std::future::pending().await,
                ("last", _) => Err(Failure::Permanent("conflict")),
                _ => Ok(Reply::Confirmed),
            }
        }
    }
    fn event(id: &str, size: u32) -> Arc<InvokeRequest> {
        Arc::new(InvokeRequest {
            version: size,
            event_id: Some(id.into()),
            ..Default::default()
        })
    }
    async fn tick(seconds: u64) {
        advance(Duration::from_secs(seconds)).await;
        yield_now().await;
    }
    #[tokio::test(start_paused = true)]
    async fn independent_fifo_timeout_release_and_logs() {
        let tmp = tempfile::tempdir().unwrap();
        let log = tmp.path().join("logs/app.log");
        let budget = Arc::new(Budget::default());
        let calls = Arc::new(Mutex::new(vec![]));
        let logger = Logger::new(log.clone()).unwrap();
        let queue = |name: &str| {
            Arc::new(Queue::new(
                Arc::new(Target {
                    name: name.into(),
                    backend: Box::new(Fake(calls.clone())),
                    logger: logger.clone(),
                }),
                budget.clone(),
            ))
        };
        let a = queue("a");
        let b = queue("b");
        a.clone().first(event("slow", 10)).await;
        a.clone().first(event("last", 20)).await;
        b.clone().first(event("fast", 262114)).await;
        a.clone().first(event("extra", 1)).await;
        b.clone().first(event("over", 262145)).await;
        a.first(event("direct", 1)).await;
        assert_eq!(budget.0.load(Ordering::Relaxed), 262144);
        yield_now().await;
        tick(1).await;
        assert_eq!(budget.0.load(Ordering::Relaxed), 30);
        tick(4).await;
        assert_eq!(calls.lock().unwrap().len(), 8);
        tick(1).await;
        tick(1).await;
        assert_eq!(calls.lock().unwrap().len(), 8);
        tick(1).await;
        timeout(Duration::from_millis(5), async {
            while budget.0.load(Ordering::Relaxed) > 0 {
                yield_now().await
            }
        })
        .await
        .unwrap();
        assert_eq!(&calls.lock().unwrap()[8..], ["slow", "last"]);
        logger.flush();
        let data = std::fs::read_to_string(log).unwrap();
        assert_eq!(data.matches("\"payload\"").count(), 5);
        for word in [
            "full",
            "oversize",
            "permanent",
            "confirmed",
            "retry",
            "timeout",
        ] {
            assert!(data.contains(word));
        }
    }
}
