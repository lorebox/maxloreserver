use lore_server::hooks::{Hook, HookContext, HookPoint, HookRegistry};
use serde_json::Value;
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

fn receiver(
    status: u16,
    delay: u64,
    reply: &'static str,
) -> (String, mpsc::Receiver<(String, Value)>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/push", listener.local_addr().unwrap());
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut reader = BufReader::new(&stream);
        let mut header = String::new();
        while !header.ends_with("\r\n\r\n") {
            if reader.read_line(&mut header).unwrap() == 0 {
                return;
            }
        }
        let header = header.to_lowercase();
        let size = header
            .lines()
            .find_map(|l| l.strip_prefix("content-length: "))
            .unwrap()
            .parse()
            .unwrap();
        let mut bytes = vec![0; size];
        reader.read_exact(&mut bytes).unwrap();
        let _ = tx.send((header, serde_json::from_slice(&bytes).unwrap()));
        thread::sleep(Duration::from_millis(delay));
        let _ = write!(
            stream,
            "HTTP/1.1 {status} test\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",
            reply.len()
        );
    });
    (url, rx)
}

fn hook(policy: &str, routes: &[(&str, &str)]) -> Box<dyn Hook> {
    hook_with_timeout(policy, routes, 250)
}

fn hook_with_timeout(policy: &str, routes: &[(&str, &str)], timeout_ms: u64) -> Box<dyn Hook> {
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let mut config =
        format!("mode='static'\ntimeout_ms={timeout_ms}\npre_failure_policy='{policy}'\n");
    for (phase, url) in routes {
        config.push_str(&format!(
            "[[routes]]\nhook_point='BranchPush'\nphase='{phase}'\nurl='{url}'\n"
        ));
    }
    registry
        .create_hook("maxloreserver", &toml::from_str(&config).unwrap())
        .unwrap()
}

fn push() -> HookContext {
    HookContext::builder()
        .correlation_id("corr")
        .hook_point(HookPoint::BranchPush)
        .repository([1; 16].into())
        .branch([2; 16].into())
        .revision([3; 32].into())
        .revision_number(42)
        .build()
}

#[tokio::test]
async fn decisions() {
    for (status, delay, body, policy, pass) in [
        (200, 0, r#"{"decision":"allow"}"#, "deny", true),
        (201, 0, r#"{"decision":"deny"}"#, "allow", false),
        (200, 0, "{}", "allow", false),
        (401, 0, "", "allow", false),
        (403, 0, "", "allow", false),
        (302, 0, "", "allow", false),
        (500, 0, "", "deny", false),
        (503, 0, "", "allow", true),
        (200, 450, "", "deny", false),
        (200, 450, "", "allow", true),
    ] {
        let (url, rx) = receiver(status, delay, body);
        let hook = hook(policy, &[("pre", &url)]);
        let other = HookContext::builder()
            .correlation_id("corr")
            .hook_point(HookPoint::Obliterate)
            .repository(Default::default())
            .build();
        hook.pre_handler(&other).await.unwrap();
        assert_eq!(hook.pre_handler(&push()).await.is_ok(), pass, "{status}");
        let (header, request) = rx.recv_timeout(Duration::from_millis(300)).unwrap();
        assert!(header.starts_with("post /push "));
        assert!(header.contains("content-type: application/json"));
        assert!(!header.contains("authorization"));
        assert_eq!(request["hook_point"], "BranchPush");
        assert_eq!(request["phase"], "pre");
        assert_eq!(request["requested_revision"], "03".repeat(32));
        assert!(request.get("actor").is_none());
    }
}

#[tokio::test]
async fn deny_overrides_unavailable_and_response_has_independent_budget() {
    // Allow scheduling jitter while keeping pre + a longer than one phase budget.
    const BUDGET_MS: u64 = 1_000;
    let slow = receiver(200, 2_400, "");
    let deny = receiver(200, 0, r#"{"decision":"deny","message":"protected"}"#);
    let h = hook_with_timeout("allow", &[("pre", &slow.0), ("pre", &deny.0)], BUDGET_MS);
    assert!(
        h.pre_handler(&push())
            .await
            .unwrap_err()
            .to_string()
            .contains("protected")
    );
    let pre = receiver(200, 640, r#"{"decision":"allow"}"#);
    let a = receiver(200, 520, r#"{"message":"a"}"#);
    let b = receiver(200, 0, r#"{"message":"b"}"#);
    let c = receiver(200, 2_400, r#"{"message":"c"}"#);
    let h = hook_with_timeout(
        "deny",
        &[
            ("pre", &pre.0),
            ("response", &a.0),
            ("response", &b.0),
            ("response", &c.0),
        ],
        BUDGET_MS,
    );
    h.pre_handler(&push()).await.unwrap();
    let start = Instant::now();
    assert_eq!(
        h.response_handler(&push()).unwrap().message.as_deref(),
        Some("a\nb")
    );
    assert!(start.elapsed() < Duration::from_millis(1_480));
    assert_eq!(a.1.recv().unwrap().1["final_revision"], "03".repeat(32));
}

#[tokio::test]
async fn post_sent_to_each_matching_target_once() {
    let a = receiver(204, 0, "");
    let b = receiver(400, 0, "");
    let h = hook("deny", &[("post", &a.0), ("post", &b.0)]);
    h.post_handler(&push()).await.unwrap();
    let (_, req) = a.1.recv_timeout(Duration::from_secs(1)).unwrap();
    assert_eq!(req, b.1.recv().unwrap().1);
    assert!(req["event_id"].is_string());
    assert!(req["occurred_at_ms"].is_number());
    assert!(req.get("final_revision").is_none());
    assert_eq!(req["revision_number"], 42);
}

#[tokio::test]
async fn rejection_status_is_actionable() {
    use lore_server::hooks::StatusCode::*;
    for (status, body, expected) in [
        (
            200,
            r#"{"decision":"deny","message":"protected"}"#,
            PermissionDenied,
        ),
        (503, "", Unavailable),
        (403, "", PermissionDenied),
        (200, "{}", FailedPrecondition),
    ] {
        let (url, _rx) = receiver(status, 0, body);
        let h = hook("deny", &[("pre", &url)]);
        let err = h.pre_handler(&push()).await.unwrap_err();
        assert_eq!(err.status_code(), Some(expected));
    }
    let a = receiver(503, 0, "");
    let b = receiver(200, 20, r#"{"decision":"deny","message":"protected"}"#);
    let h = hook("deny", &[("pre", &a.0), ("pre", &b.0)]);
    let err = h.pre_handler(&push()).await.unwrap_err();
    assert_eq!(err.status_code(), Some(PermissionDenied));
    assert!(err.to_string().contains("protected"));
}
