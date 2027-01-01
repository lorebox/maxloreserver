use crate::connection::Connection;
use crate::{
    context,
    hook::{Backend, Failure, Reply, Result, tls_error},
    logger::Logger,
    v1::*,
};
use hook_service_client::HookServiceClient;
use invoke_response::Result as Output;
use prost::Message;
use serde_json::json;
use std::error::Error;
use std::{
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    sync::Notify,
    time::{Instant, sleep, timeout},
};
use tonic::{
    Code, Request, Status,
    metadata::{Ascii, MetadataValue},
    transport::{Channel, ClientTlsConfig, Endpoint},
};

const REFRESH: Duration = Duration::from_secs(10);
const HANDSHAKE: Duration = Duration::from_secs(5);

fn offer() -> DiscoverRequest {
    let mut capabilities = vec![];
    for &p in lore_server::hooks::HookPoint::all() {
        let point = context::point(p);
        for phase in [Phase::Pre, Phase::Post, Phase::Response] {
            if phase != Phase::Response || point == HookPoint::BranchPush {
                capabilities.push(Capability {
                    hook_point: point.into(),
                    phase: phase.into(),
                });
            }
        }
    }
    DiscoverRequest {
        supported_versions: vec![1],
        managed: None,
        capabilities,
    }
}
fn validate(reply: DiscoverResponse) -> std::result::Result<Vec<Capability>, Failure> {
    let offered = offer();
    if reply.selected_version != 1
        || reply
            .capabilities
            .iter()
            .any(|cap| !offered.capabilities.contains(cap))
    {
        return Err(Failure::Retry("incompatible"));
    }
    Ok(reply.capabilities)
}

struct Selection {
    epoch: u64,
    last: Option<Vec<Capability>>,
    error: Option<Failure>,
    channel: Option<Channel>,
}
struct State {
    managed: Option<Arc<crate::managed::Managed>>,
    selection: Mutex<Selection>,
    wake: Notify,
}
impl Default for State {
    fn default() -> Self {
        Self {
            managed: None,
            selection: Mutex::new(Selection {
                epoch: 0,
                channel: None,
                last: None,
                error: Some(Failure::Retry("pending")),
            }),
            wake: Notify::new(),
        }
    }
}
impl State {
    fn select(
        &self,
        hook_point: i32,
        phase: i32,
    ) -> std::result::Result<Option<(u64, Channel)>, Failure> {
        let s = self.selection.lock().unwrap();
        if s.last
            .as_ref()
            .is_some_and(|caps| !caps.contains(&Capability { hook_point, phase }))
        {
            return Ok(None);
        }
        match s.error {
            Some(e) => Err(e),
            None => Ok(Some((
                s.epoch,
                s.channel.clone().expect("negotiated channel"),
            ))),
        }
    }
    fn lose(&self, epoch: u64, error: Failure) {
        let mut s = self.selection.lock().unwrap();
        if s.epoch != epoch {
            return;
        }
        if s.error.is_none() {
            if let Some(m) = &self.managed {
                m.disconnected();
            }
            self.wake.notify_one();
        }
        if !matches!(s.error, Some(Failure::Retry(_))) {
            s.error = Some(error);
        }
    }
    async fn run<F: Future<Output = std::result::Result<DiscoverResponse, Failure>> + Send>(
        &self,
        open: impl Fn() -> Connection + Send,
        mut discover: impl FnMut(Channel) -> F + Send,
        log: Logger,
    ) {
        loop {
            let mut connection = open();
            loop {
                let call = timeout(HANDSHAKE, discover(connection.channel.clone()));
                let result = tokio::select! {
                    biased;
                    _=self.wake.notified()=>break,
                    reply=call=>reply.unwrap_or(Err(Failure::Unavailable("timeout"))).and_then(validate),
                };
                let caps = match result {
                    Ok(caps) => caps,
                    Err(error) => {
                        if let Some(m) = &self.managed {
                            m.disconnected();
                        }
                        {
                            let mut s = self.selection.lock().unwrap();
                            s.channel = None;
                            // A network failure cannot clear a previous security failure.
                            if !matches!(s.error,Some(Failure::Retry(reason)) if reason!="pending")
                                || !matches!(error, Failure::Unavailable(_))
                            {
                                s.error = Some(error);
                            }
                        }
                        log.write(
                            json!({"phase":"discover","status":"failed","reason":error.reason()}),
                        );
                        sleep(REFRESH).await;
                        break;
                    }
                };
                let changed = {
                    let mut s = self.selection.lock().unwrap();
                    if s.channel.is_some() && s.error.is_some() {
                        // An invocation invalidated this connection during the refresh.
                        break;
                    }
                    let changed = s.error.is_some() || s.last.as_ref() != Some(&caps);
                    // Only replacing the transport invalidates in-flight failures.
                    if s.channel.is_none() {
                        s.epoch += 1;
                        s.channel = Some(connection.channel.clone());
                    }
                    s.error = None;
                    s.last = Some(caps.clone());
                    changed
                };
                if changed {
                    let selected: Vec<_> = caps
                        .iter()
                        .map(|c| format!("{:?}.{:?}", c.hook_point(), c.phase()))
                        .collect();
                    log.write(json!({"phase":"discover","status":"ready","selected":selected}));
                }
                tokio::select! {
                    _=self.wake.notified()=>break,
                    _=connection.closed.changed()=>{
                        let mut s=self.selection.lock().unwrap();
                        s.error.get_or_insert(Failure::Unavailable("disconnected"));
                        break;
                    }
                    _=sleep(REFRESH)=>{}
                }
            }
            self.selection.lock().unwrap().channel = None;
        }
    }
}

#[derive(Clone)]
pub struct Discovery {
    state: Arc<State>,
    auth: MetadataValue<Ascii>,
}

impl Discovery {
    pub fn start(
        managed: Arc<crate::managed::Managed>,
        endpoint: &url::Url,
        token: &str,
        logger: Logger,
    ) -> std::result::Result<Self, &'static str> {
        let mut endpoint =
            Endpoint::from_shared(endpoint.to_string()).map_err(|_| "invalid endpoint")?;
        if endpoint.uri().scheme_str() == Some("https") {
            endpoint = endpoint
                .tls_config(ClientTlsConfig::new().with_native_roots())
                .map_err(|_| "TLS initialization failed")?;
        }
        let mut auth: MetadataValue<Ascii> = format!("Bearer {token}")
            .parse()
            .map_err(|_| "invalid token")?;
        auth.set_sensitive(true);
        let this = Self {
            state: Arc::new(State {
                managed: Some(managed.clone()),
                ..Default::default()
            }),
            auth,
        };
        let worker = this.clone();
        tokio::spawn(async move {
            worker
                .state
                .run(
                    || Connection::open(&endpoint),
                    |channel| async {
                        let mut message = offer();
                        message.managed = Some(managed.report());
                        let req = worker.request(message, HANDSHAKE);
                        let reply = HookServiceClient::new(channel.clone())
                            .discover(req)
                            .await
                            .map(tonic::Response::into_inner)
                            .map_err(|s| match classify(&s) {
                                e @ Failure::Unavailable(_) => e,
                                e => Failure::Retry(e.reason()),
                            })?;
                        validate(reply.clone())?;
                        let pending = {
                            let selection = worker.state.selection.lock().unwrap();
                            if selection.channel.is_some() && selection.error.is_some() {
                                return Err(Failure::Retry("stale"));
                            }
                            managed.target(reply.managed.as_ref())
                        };
                        if let Some(epoch) = pending {
                            let t = reply.managed.clone().unwrap();
                            let req = worker.request(
                                CommandRequest {
                                    protocol: 1,
                                    digest: t.digest.clone(),
                                },
                                HANDSHAKE,
                            );
                            let m = managed.clone();
                            tokio::spawn(async move {
                                let result = async {
                                    let response = timeout(
                                        HANDSHAKE,
                                        HookServiceClient::new(channel)
                                            .max_decoding_message_size((2 << 20) + 256)
                                            .get_command_hooks(req),
                                    )
                                    .await
                                    .map_err(|_| "timeout")?
                                    .map_err(|_| "download")?
                                    .into_inner();
                                    if response.digest != t.digest {
                                        return Err("invalid");
                                    }
                                    let copy = m.clone();
                                    tokio::task::spawn_blocking(move || {
                                        copy.install(
                                            &response.manifest,
                                            &t.digest,
                                            &t.blocked_pre,
                                            epoch,
                                        )
                                    })
                                    .await
                                    .map_err(|_| "cache")?
                                }
                                .await;
                                m.finish(epoch, result);
                            });
                        }
                        Ok(reply)
                    },
                    logger,
                )
                .await;
        });
        Ok(this)
    }
    fn request<T>(&self, payload: T, budget: Duration) -> Request<T> {
        let mut r = Request::new(payload);
        r.metadata_mut().insert("authorization", self.auth.clone());
        r.set_timeout(budget);
        r
    }
}

fn classify(s: &Status) -> Failure {
    if tls_error(s) {
        return Failure::Retry("certificate");
    }
    // Our TCP connector returns io::Error. Tonic also wraps its own TLS
    // protocol errors (notably missing h2 ALPN) in ConnectError/UNAVAILABLE.
    let mut cause = s.source();
    while let Some(err) = cause {
        if let Some(connect) = err.downcast_ref::<tonic::ConnectError>()
            && !connect.0.is::<std::io::Error>()
        {
            return Failure::Retry("incompatible");
        }
        cause = err.source();
    }
    // Tonic reports its own grpc-timeout timer as CANCELLED. A remote
    // cancellation with identical text does not carry the typed cause.
    if s.code() == Code::Cancelled {
        let mut source = s.source();
        while let Some(cause) = source {
            if cause.is::<tonic::TimeoutExpired>() {
                return Failure::Unavailable("timeout");
            }
            source = cause.source();
        }
    }
    match s.code() {
        Code::Unavailable => Failure::Unavailable("unavailable"),
        Code::DeadlineExceeded => Failure::Unavailable("deadline"),
        Code::ResourceExhausted => Failure::Retry("exhausted"),
        Code::Unauthenticated | Code::PermissionDenied => Failure::Retry("authentication"),
        Code::InvalidArgument => Failure::Permanent("invalid_argument"),
        Code::AlreadyExists => Failure::Permanent("conflict"),
        Code::FailedPrecondition => Failure::Permanent("precondition"),
        Code::Unimplemented => Failure::Permanent("incompatible"),
        _ => Failure::Retry("rpc_error"),
    }
}
fn decode(req: &InvokeRequest, reply: InvokeResponse) -> Result {
    match (req.phase(), reply.result) {
        (Phase::Pre, Some(Output::Pre(p))) => match p.decision() {
            Decision::Allow => Ok(Reply::Allow),
            Decision::Deny => Ok(Reply::Deny(p.message.unwrap_or_else(|| "denied".into()))),
            _ => Err(Failure::Retry("invalid_decision")),
        },
        (Phase::Post, Some(Output::Post(p))) if Some(&p.event_id) == req.event_id.as_ref() => {
            Ok(Reply::Confirmed)
        }
        (Phase::Post, _) => Err(Failure::Retry("invalid_ack")),
        (Phase::Response, Some(Output::Response(r))) => Ok(Reply::Message(r.message)),
        _ => Err(Failure::Retry("invalid_phase")),
    }
}

#[async_trait::async_trait]
impl Backend for Discovery {
    fn pre_blocker(&self) -> Option<Failure> {
        self.state
            .selection
            .lock()
            .unwrap()
            .error
            .filter(|e| !matches!(e, Failure::Unavailable(_)))
    }

    fn size(&self, req: &InvokeRequest) -> usize {
        req.encoded_len()
    }
    async fn invoke(&self, r: &InvokeRequest, deadline: Instant) -> Result {
        let Some((epoch, channel)) = self.state.select(r.hook_point, r.phase)? else {
            return Ok(Reply::Skipped);
        };
        let budget = deadline.saturating_duration_since(Instant::now());
        if budget.is_zero() {
            return Err(Failure::Unavailable("timeout"));
        }
        let req = self.request(r.clone(), budget);
        match HookServiceClient::new(channel).invoke(req).await {
            Ok(response) => decode(r, response.into_inner()),
            Err(status) => {
                let error = classify(&status);
                match error {
                    Failure::Retry("authentication" | "certificate")
                    | Failure::Unavailable("unavailable") => self.state.lose(epoch, error),
                    Failure::Permanent("incompatible") => {
                        self.state.lose(epoch, Failure::Retry("incompatible"))
                    }
                    _ => {}
                }
                Err(error)
            }
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::{task::yield_now, time::advance};

    #[test]
    fn selection_and_response_validation() {
        let post = Capability {
            hook_point: 1,
            phase: 2,
        };
        for (version, caps, ok) in [
            (1, vec![post], true),
            (1, vec![], true),
            (2, vec![], false),
            (
                1,
                vec![Capability {
                    hook_point: 2,
                    phase: 3,
                }],
                false,
            ),
            (
                1,
                vec![Capability {
                    hook_point: 0,
                    phase: 1,
                }],
                false,
            ),
        ] {
            assert_eq!(
                validate(DiscoverResponse {
                    selected_version: version,
                    managed: None,
                    capabilities: caps
                })
                .is_ok(),
                ok
            );
        }
        for phase in [Phase::Pre, Phase::Post, Phase::Response] {
            let request = InvokeRequest {
                phase: phase.into(),
                ..Default::default()
            };
            assert!(decode(&request, InvokeResponse::default()).is_err());
            assert!(
                decode(
                    &request,
                    InvokeResponse {
                        result: Some(invoke_response::Result::Pre(PreResult::default()))
                    }
                )
                .is_err()
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn idle_retry_sticky_auth_and_replace() {
        let dir = tempfile::tempdir().unwrap();
        let log = Logger::new(dir.path().join("logs/app.log")).unwrap();
        let reader = log.clone();
        let count = Arc::new(AtomicUsize::default());
        let state = Arc::new(State::default());
        assert!(matches!(state.select(1, 1), Err(Failure::Retry(_))));
        let worker = state.clone();
        let n = count.clone();
        tokio::spawn(async move {
            worker
                .run(
                    || Connection::open(&Endpoint::from_static("http://127.0.0.1:1")),
                    |_| async {
                        match n.fetch_add(1, Ordering::Relaxed) {
                            0 | 2 => Err(Failure::Unavailable("network")),
                            1 => Err(Failure::Retry("authentication")),
                            3 | 4 => Ok(DiscoverResponse {
                                selected_version: 1,
                                managed: None,
                                capabilities: vec![Capability {
                                    hook_point: 1,
                                    phase: 2,
                                }],
                            }),
                            _ => Ok(DiscoverResponse {
                                selected_version: 1,
                                managed: None,
                                capabilities: vec![],
                            }),
                        }
                    },
                    log,
                )
                .await
        });
        yield_now().await;
        assert!(matches!(state.select(1, 1), Err(Failure::Unavailable(_))));
        advance(Duration::from_secs(9)).await;
        yield_now().await;
        assert_eq!(count.load(Ordering::Relaxed), 1);
        for seconds in [1, 10] {
            advance(Duration::from_secs(seconds)).await;
            yield_now().await;
            assert!(matches!(state.select(1, 1), Err(Failure::Retry(_))));
        }
        advance(Duration::from_secs(10)).await;
        yield_now().await;
        let (epoch, _) = state.select(1, 2).unwrap().unwrap();
        assert!(state.select(1, 1).unwrap().is_none());
        assert!(state.select(4, 1).unwrap().is_none());
        // Authentication can fail on an RPC that began before an idle refresh.
        advance(REFRESH).await;
        yield_now().await;
        assert_eq!(count.load(Ordering::Relaxed), 5);
        state.lose(epoch, Failure::Retry("revoked"));
        assert!(state.select(1, 2).is_err());
        assert!(state.select(4, 1).unwrap().is_none());
        yield_now().await;
        assert!(state.select(1, 2).unwrap().is_none());
        reader.flush();
        let data = std::fs::read_to_string(dir.path().join("logs/app.log")).unwrap();
        assert!(data.contains("ready") && data.contains("authentication"));
    }
}

#[cfg(test)]
#[test]
fn typed_timeout_is_distinct_from_remote_cancellation() {
    let local = Status::from_error(Box::new(tonic::TimeoutExpired(())));
    assert_eq!(local.code(), Code::Cancelled);
    assert!(matches!(classify(&local), Failure::Unavailable(_)));
    assert!(!matches!(
        classify(&Status::cancelled("Timeout expired")),
        Failure::Unavailable(_)
    ));
}

#[cfg(test)]
#[tokio::test(start_paused = true)]
async fn in_flight_pre_cannot_fail_open_after_revocation() {
    use crate::hook::Target;
    use hyper_util::rt::TokioIo;
    let dir = tempfile::tempdir().unwrap();
    let state = Arc::new(State::default());
    let channel =
        Endpoint::from_static("http://localhost").connect_with_connector_lazy(tower::service_fn(
            |_| std::future::pending::<std::io::Result<TokioIo<tokio::net::TcpStream>>>(),
        ));
    *state.selection.lock().unwrap() = Selection {
        epoch: 1,
        last: Some(offer().capabilities),
        error: None,
        channel: Some(channel),
    };
    let target = Target {
        backend: Box::new(Discovery {
            state: state.clone(),
            auth: "Bearer test".parse().unwrap(),
        }),
        name: "platform".into(),
        logger: Logger::new(dir.path().join("app.log")).unwrap(),
    };
    let request = InvokeRequest {
        hook_point: HookPoint::BranchPush.into(),
        phase: Phase::Pre.into(),
        ..Default::default()
    };
    let deadline = Instant::now() + Duration::from_secs(1);
    let (outcome, _) = tokio::join!(target.send(&request, deadline), async {
        sleep(Duration::from_millis(50)).await;
        state.lose(1, Failure::Retry("authentication"));
    });
    assert_eq!(outcome, Err(Failure::Retry("authentication")));
}
