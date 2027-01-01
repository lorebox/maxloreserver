use crate::{
    NAME,
    config::{Config, Mode},
    context,
    delivery::{Budget, Queue},
    logger::Logger,
    static_routes::Http,
    v1::{InvokeRequest, Phase},
};
use futures::future::join_all;
use lore_server::hooks::{Hook, HookContext, HookError, HookPoint, HookResponse, StatusCode};
use serde_json::json;
use std::{
    sync::{Arc, mpsc},
    time::Duration,
};
use tokio::{
    runtime::Runtime,
    time::{Instant, timeout_at},
};

#[derive(Debug, PartialEq)]
pub enum Reply {
    Allow,
    Deny(String),
    Message(String),
    Confirmed,
    Skipped,
}
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Failure {
    Unavailable(&'static str),
    Retry(&'static str),
    Permanent(&'static str),
}
impl Failure {
    fn pre_status(self) -> StatusCode {
        match self {
            Self::Unavailable(_) => StatusCode::Unavailable,
            Self::Permanent("authentication") | Self::Retry("authentication") => {
                StatusCode::PermissionDenied
            }
            _ => StatusCode::FailedPrecondition,
        }
    }

    pub fn reason(self) -> &'static str {
        match self {
            Self::Unavailable(v) | Self::Retry(v) | Self::Permanent(v) => v,
        }
    }
}

pub fn tls_error(mut e: &(dyn std::error::Error + 'static)) -> bool {
    loop {
        if let Some(io) = e.downcast_ref::<std::io::Error>() {
            if io.kind() == std::io::ErrorKind::InvalidData {
                return true;
            }
            // io::Error::source skips the wrapped error itself.
            if let Some(inner) = io.get_ref() {
                e = inner;
                continue;
            }
        }
        if e.is::<rustls::Error>() {
            return true;
        }
        match e.source() {
            Some(source) => e = source,
            None => return false,
        }
    }
}

pub type Result = std::result::Result<Reply, Failure>;
#[async_trait::async_trait]
pub trait Backend: Send + Sync {
    fn size(&self, req: &InvokeRequest) -> usize;
    fn pre_blocker(&self) -> Option<Failure> {
        None
    }
    async fn invoke(&self, req: &InvokeRequest, deadline: Instant) -> Result;
}
pub struct Target {
    pub name: String,
    pub backend: Box<dyn Backend>,
    pub logger: Logger,
}
impl Target {
    pub async fn send(&self, r: &InvokeRequest, deadline: Instant) -> Result {
        let result = timeout_at(deadline, self.backend.invoke(r, deadline))
            .await
            .unwrap_or(Err(Failure::Unavailable("timeout")));
        // Another call may have invalidated the registration while this one
        // was running, even when the outer timer cancelled the RPC.
        if r.phase() == Phase::Pre
            && matches!(result, Ok(Reply::Allow) | Err(Failure::Unavailable(_)))
            && let Some(error) = self.backend.pre_blocker()
        {
            return Err(error);
        }
        result
    }
}

struct Route {
    filter: Option<(HookPoint, Phase)>,
    queue: Arc<Queue>,
}
pub struct RepositoryHook {
    managed: Option<Arc<crate::managed::Managed>>,
    runtime: Option<Runtime>,
    routes: Vec<Route>,
    timeout: Duration,
    allow_unavailable: bool,
    logger: Logger,
}

impl Drop for RepositoryHook {
    fn drop(&mut self) {
        if let Some(runtime) = self.runtime.take() {
            runtime.shutdown_background();
        }
    }
}

impl RepositoryHook {
    pub fn new(config: Config) -> std::result::Result<Self, HookError> {
        let logger = Logger::new("logs/app.log".into())
            .map_err(|_| HookError::init_error(NAME, "cannot start log writer"))?;
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .map_err(|_| HookError::init_error(NAME, "runtime unavailable"))?;
        let mut hook = Self {
            runtime: Some(runtime),
            managed: None,
            routes: vec![],
            timeout: config.timeout,
            allow_unavailable: config.allow_unavailable,
            logger: logger.clone(),
        };
        let budget = Arc::new(Budget::default());
        let mut add = |name, filter, backend: Box<dyn Backend>| {
            let target = Arc::new(Target {
                name,
                backend,
                logger: logger.clone(),
            });
            hook.routes.push(Route {
                filter,
                queue: Arc::new(Queue::new(target, budget.clone())),
            });
        };
        match config.mode {
            Mode::Static(routes) => {
                let client = reqwest::Client::builder()
                    .redirect(reqwest::redirect::Policy::none())
                    .build()
                    .map_err(|_| HookError::init_error(NAME, "HTTP client unavailable"))?;
                for (index, route) in routes.into_iter().enumerate() {
                    add(
                        format!("routes[{index}]"),
                        Some((route.point, route.phase)),
                        Box::new(Http {
                            client: client.clone(),
                            url: route.url,
                            token: config.token.clone(),
                        }),
                    );
                }
            }
            Mode::Discovery(url) => {
                let _enter = hook.runtime.as_ref().unwrap().enter();
                let identity = crate::managed::sha(
                    format!("{}\0{}", url, config.token.as_deref().unwrap()).as_bytes(),
                );
                let root = std::env::current_dir()
                    .map_err(|_| HookError::init_error(NAME, "invalid working directory"))?
                    .join("managed-hooks");
                let managed = Arc::new(
                    crate::managed::Managed::open(root, &identity, config.managed)
                        .map_err(|e| HookError::init_error(NAME, e))?,
                );
                if config.managed {
                    hook.managed = Some(managed.clone());
                }
                let backend = crate::discovery::Discovery::start(
                    managed,
                    &url,
                    config.token.as_deref().unwrap(),
                    logger.clone(),
                )
                .map_err(|e| HookError::init_error(NAME, e))?;
                add("platform".into(), None, Box::new(backend));
            }
        }
        Ok(hook)
    }
    fn matching(&self, ctx: &HookContext, phase: Phase) -> Vec<Arc<Queue>> {
        self.routes
            .iter()
            .filter(|r| r.filter.is_none_or(|f| f == (ctx.hook_point(), phase)))
            .map(|r| r.queue.clone())
            .collect()
    }
    fn runtime(&self) -> &Runtime {
        self.runtime.as_ref().unwrap()
    }
}

#[async_trait::async_trait]
impl Hook for RepositoryHook {
    fn name(&self) -> &'static str {
        NAME
    }
    fn hook_points(&self) -> &'static [HookPoint] {
        HookPoint::all()
    }
    fn pre_handler_timeout(&self) -> Option<Duration> {
        Some(self.timeout + Duration::from_millis(if self.managed.is_some() { 30100 } else { 100 }))
    }

    async fn pre_handler(&self, ctx: &HookContext) -> std::result::Result<(), HookError> {
        if let Some(m) = &self.managed {
            m.pre(ctx).await?
        }
        let deadline = Instant::now() + self.timeout;
        let routes = self.matching(ctx, Phase::Pre);
        if routes.is_empty() {
            return Ok(());
        }
        let req = context::map(ctx, Phase::Pre);
        let allow = self.allow_unavailable;
        let logger = self.logger.clone();
        let denied = self
            .runtime()
            .spawn(async move {
                let results = join_all(routes.iter().map(|r| r.target.send(&req, deadline))).await;
                let mut denied = None;
                let mut failed = None;
                let mut failures = Vec::new();
                for (route, outcome) in routes.iter().zip(results) {
                    match outcome {
                        Ok(Reply::Allow | Reply::Skipped) => {}
                        Ok(Reply::Deny(message)) => {
                            denied.get_or_insert_with(|| {
                                HookError::rejected(NAME, message, StatusCode::PermissionDenied)
                            });
                        }
                        Err(error) => {
                            failures
                                .push(json!({"target":route.target.name,"reason":error.reason()}));
                            if !(allow && matches!(error, Failure::Unavailable(_))) {
                                // Never let a retryable outage hide a non-retryable failure.
                                if failed.is_none() || !matches!(error, Failure::Unavailable(_)) {
                                    failed = Some(HookError::rejected(
                                        NAME,
                                        "pre check failed",
                                        error.pre_status(),
                                    ));
                                }
                            }
                        }
                        _ => {
                            failed = Some(HookError::rejected_default(NAME, "invalid pre result"));
                        }
                    }
                }
                let denied = denied.or(failed);
                logger.write(json!({
                    "phase": "pre",
                    "correlation_id": req.correlation_id,
                    "decision": if denied.is_none() {"allow"} else {"deny"},
                    "failures": failures
                }));
                denied
            })
            .await
            .map_err(|_| HookError::rejected_default(NAME, "pre check interrupted"))?;
        match denied {
            Some(error) => Err(error),
            None => Ok(()),
        }
    }

    fn response_handler(&self, ctx: &HookContext) -> std::result::Result<HookResponse, HookError> {
        let deadline = Instant::now() + self.timeout;
        let routes = self.matching(ctx, Phase::Response);
        if routes.is_empty() {
            return Ok(HookResponse::empty());
        }
        let req = Arc::new(context::map(ctx, Phase::Response));
        let (tx, rx) = mpsc::channel();
        for (index, route) in routes.into_iter().enumerate() {
            let req = req.clone();
            let tx = tx.clone();
            self.runtime().spawn(async move {
                match route.target.send(&req, deadline).await {
                    Ok(Reply::Message(text)) if !text.is_empty() => {
                        let _ = tx.send((index, text));
                    }
                    Err(error) => route.target.logger.write(json!({
                        "phase": "response",
                        "correlation_id": req.correlation_id,
                        "target": route.target.name,
                        "reason": error.reason()
                    })),
                    _ => {}
                }
            });
        }
        drop(tx);
        let mut messages = Vec::new();
        while let Ok(item) = rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
            messages.push(item);
        }
        messages.sort_by_key(|e| e.0);
        let text = messages
            .into_iter()
            .map(|(_, v)| v)
            .collect::<Vec<_>>()
            .join("\n");
        Ok(if text.is_empty() {
            HookResponse::empty()
        } else {
            HookResponse::with_message(text)
        })
    }

    async fn post_handler(&self, ctx: &HookContext) -> std::result::Result<(), HookError> {
        let req = Arc::new(context::map(ctx, Phase::Post));
        let routes = self.matching(ctx, Phase::Post);
        let platform = self.runtime().spawn(async move {
            join_all(routes.into_iter().map(|q| q.first(req.clone()))).await;
        });
        let native = async {
            if let Some(m) = &self.managed {
                m.post(ctx).await?
            }
            Ok(())
        };
        let (p, n) = tokio::join!(platform, native);
        p.map_err(|_| HookError::execution_failed(NAME, "post interrupted"))?;
        n
    }
}

#[test]
fn wrapped_tls_errors_are_not_transient() {
    use std::io::{Error, ErrorKind};
    let invalid = Error::new(ErrorKind::InvalidData, "invalid certificate");
    assert!(tls_error(&Error::other(invalid)));
    assert!(!tls_error(&Error::other(Error::from(ErrorKind::TimedOut))));
}
