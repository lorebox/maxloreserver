use lore_server::hooks::{HookContext, HookPoint, HookRegistry};
use std::time::Duration;

#[tokio::test]
#[ignore = "Run via tests/secure.py"]
async fn secure_routes() {
    let dir = std::env::current_dir().unwrap();
    let address = std::env::var("RECEIVER").unwrap();
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let cfg = format!(
        r#"
mode="static"
token="shared-private"
pre_failure_policy="allow"
[[routes]]
hook_point="BranchPush"
phase="pre"
url="{address}/pre"
[[routes]]
hook_point="BranchPush"
phase="post"
url="{address}/post"
[[routes]]
hook_point="BranchPush"
phase="response"
url="{address}/response"
"#
    );
    let h = registry
        .create_hook("maxloreserver", &toml::from_str(&cfg).unwrap())
        .unwrap();
    let ctx = HookContext::builder()
        .correlation_id("secure")
        .hook_point(HookPoint::BranchPush)
        .repository([1; 16].into())
        .branch([2; 16].into())
        .revision([3; 32].into())
        .revision_number(42)
        .build();
    h.pre_handler(&ctx).await.unwrap();
    h.post_handler(&ctx).await.unwrap();
    assert_eq!(
        h.response_handler(&ctx).unwrap().message.as_deref(),
        Some("link")
    );
    tokio::time::sleep(Duration::from_millis(3450)).await;
    let bad = cfg.replace("localhost", "127.0.0.1");
    let hook = registry
        .create_hook("maxloreserver", &toml::from_str(&bad).unwrap())
        .unwrap();
    assert!(hook.pre_handler(&ctx).await.is_err());
    let broken = cfg.replace("/response", "/error").replace("/pre", "/error");
    let hook = registry
        .create_hook("maxloreserver", &toml::from_str(&broken).unwrap())
        .unwrap();
    hook.pre_handler(&ctx).await.unwrap();
    assert_eq!(hook.response_handler(&ctx).unwrap().message, None);
    for _ in 0..100 {
        if std::fs::read_to_string(dir.join("logs/app.log"))
            .unwrap_or_default()
            .contains("\"phase\":\"response\"")
        {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let log = std::fs::read_to_string(dir.join("logs/app.log")).unwrap();
    let entries: Vec<serde_json::Value> = log
        .lines()
        .map(|v| serde_json::from_str(v).unwrap())
        .collect();
    assert!(entries.iter().any(|r| r["phase"] == "pre"
        && r["decision"] == "allow"
        && r["failures"][0]["reason"] == "http_5xx"));
    assert!(
        entries
            .iter()
            .any(|r| r["phase"] == "response" && r["reason"] == "http_5xx")
    );
    assert!(
        entries.iter().all(|r| r["correlation_id"] == "secure"),
        "{log}"
    );
    assert!(!log.contains("shared-private") && !log.to_lowercase().contains("authorization"));
    assert!(log.contains("confirmed") && log.contains("pre") && log.contains("retry"));
    assert_eq!(log.matches("\"payload\"").count(), 1);
}

#[tokio::test]
#[ignore = "Run via tests/interop.py"]
async fn discovery_transport() {
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let endpoint = std::env::var("RECEIVER").unwrap();
    let cfg = format!(
        "mode='discovery'\nendpoint='{endpoint}'\ntoken='shared-private'\ntimeout_ms=5000\npre_failure_policy='allow'"
    );
    let hook = registry
        .create_hook("maxloreserver", &toml::from_str(&cfg).unwrap())
        .unwrap();
    let ctx = HookContext::builder()
        .correlation_id("secure")
        .hook_point(HookPoint::BranchPush)
        .repository([1; 16].into())
        .branch([2; 16].into())
        .revision([3; 32].into())
        .revision_number(42)
        .build();
    let log = || std::fs::read_to_string("logs/app.log").unwrap_or_default();
    for _ in 0..100 {
        if log().contains("ready") {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(log().contains("ready"), "{}", log());
    let start = std::time::Instant::now();
    hook.pre_handler(&ctx).await.unwrap();
    assert!(start.elapsed() > Duration::from_secs(1));
    use lore_server::hooks::StatusCode;
    for (actor, expected) in [
        ("blocked", StatusCode::PermissionDenied),
        ("unmapped", StatusCode::FailedPrecondition),
    ] {
        let request = HookContext::builder()
            .correlation_id("status")
            .hook_point(HookPoint::BranchPush)
            .repository([1; 16].into())
            .branch([2; 16].into())
            .revision([3; 32].into())
            .user(actor)
            .build();
        assert_eq!(
            hook.pre_handler(&request).await.unwrap_err().status_code(),
            Some(expected)
        );
    }
    hook.post_handler(&ctx).await.unwrap();
    assert_eq!(
        hook.response_handler(&ctx).unwrap().message.as_deref(),
        Some("ok")
    );
    tokio::time::sleep(Duration::from_millis(3500)).await;
    let logs = log();
    for word in ["confirmed", "invalid_ack", "queued"] {
        assert!(logs.contains(word), "{logs}");
    }
    assert_eq!(logs.matches("\"payload\"").count(), 1);
    assert!(!logs.contains("shared-private"));
    let mut invalid = vec![(cfg.replace("shared-private", "revoked"), "authentication")];
    if endpoint.starts_with("https:") {
        invalid.push((cfg.replace("localhost", "127.0.0.1"), "certificate"));
    }
    for (bad, reason) in invalid {
        let h = registry
            .create_hook("maxloreserver", &toml::from_str(&bad).unwrap())
            .unwrap();
        for _ in 0..100 {
            if log().contains(reason) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(log().contains(reason), "{}", log());
        assert!(h.pre_handler(&ctx).await.is_err(), "{}", log());
    }
}

#[tokio::test]
#[ignore = "Run via tests/secure.py"]
async fn discovery_requires_http2() {
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let endpoint = std::env::var("RECEIVER").unwrap();
    // Check native root loading and hostname validation independently of h2.
    let probe = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
        .head(&endpoint)
        .send()
        .await
        .expect("TLS handshake with the local test CA failed");
    assert_eq!(probe.status(), reqwest::StatusCode::NO_CONTENT);
    let cfg = format!(
        "mode='discovery'\nendpoint='{endpoint}'\ntoken='shared-private'\npre_failure_policy='allow'"
    );
    let hook = registry
        .create_hook("maxloreserver", &toml::from_str(&cfg).unwrap())
        .unwrap();
    let ctx = HookContext::builder()
        .correlation_id("alpn")
        .hook_point(HookPoint::BranchPush)
        .repository([1; 16].into())
        .build();
    let log = || std::fs::read_to_string("logs/app.log").unwrap_or_default();
    for _ in 0..150 {
        if log().contains("\"status\":\"failed\"") {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(log().contains("\"status\":\"failed\""), "{}", log());
    assert!(hook.pre_handler(&ctx).await.is_err(), "{}", log());
    assert!(log().contains("incompatible"), "{}", log());
}
