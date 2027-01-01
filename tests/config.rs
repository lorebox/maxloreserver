use lore_server::hooks::{HookRegistry, HookSettings};
use std::collections::HashMap;
use std::time::Duration;

fn load(input: &str) -> Result<Duration, String> {
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let value: toml::Value = toml::from_str(input).unwrap();
    let settings: HashMap<String, HookSettings> = value["hooks"].clone().try_into().unwrap();
    let hooks = registry
        .create_enabled_hooks(&settings)
        .map_err(|e| e.to_string())?;
    Ok(hooks[0].1.pre_handler_timeout().unwrap_or_default())
}

fn example(mode: &str) -> &'static str {
    find_example(include_str!("../README.md"), mode)
}

#[test]
fn readme_examples_support_windows_line_endings() {
    let windows = include_str!("../README.md")
        .replace("\r\n", "\n")
        .replace('\n', "\r\n");
    for mode in ["static", "discovery"] {
        assert_eq!(
            find_example(&windows, mode).replace("\r\n", "\n"),
            example(mode).replace("\r\n", "\n")
        );
    }
}

fn find_example<'a>(readme: &'a str, mode: &str) -> &'a str {
    readme
        .split("```toml")
        .skip(1)
        .filter_map(|s| s.strip_prefix("\r\n").or_else(|| s.strip_prefix('\n')))
        .filter_map(|s| s.split_once("```").map(|(block, _)| block))
        .find(|s| s.contains(&format!("mode = \"{mode}\"")))
        .unwrap_or_else(|| panic!("missing README TOML example for {mode}"))
}

#[test]
fn readme_examples_reserve_outer_timeout() {
    for (mode, ms) in [("static", 1000), ("discovery", 5000)] {
        let duration = load(&example(mode).replace("box.example:443", "127.0.0.1:1")).unwrap();
        assert!(duration > Duration::from_millis(ms), "{mode}: {duration:?}");
    }
}

#[test]
fn invalid_config_names_field_without_leaking_secrets() {
    let input = example("static").replace("# token", "token");
    let discovery = example("discovery");
    for (config, field) in [
        (input.replace("BranchPush", "Unknown"), "hook_point"),
        (
            input
                .replace("BranchPush", "BranchCreate")
                .replace("\"post\"", "\"response\""),
            "phase",
        ),
        (input.replace("https:", "http:"), "url"),
        (
            input.replace("token =", "endpoint = 'https://box.example'\ntoken ="),
            "endpoint",
        ),
        (
            input.replace("token =", "timeout_ms = 0\ntoken ="),
            "timeout_ms",
        ),
        (
            input.replace("token =", "pre_failure_policy = 'ignore'\ntoken ="),
            "pre_failure_policy",
        ),
        (
            format!("{input}\npre_failure_policy = 'allow'"),
            "pre_failure_policy",
        ),
        (format!("{input}\ntoken = 'private'"), "token"),
        (discovery.replace("<registration-token>", ""), "token"),
        (discovery.replace("https:", "http:"), "endpoint"),
        (format!("{discovery}\nroutes = []"), "routes"),
    ] {
        let error = load(&config).expect_err(field);
        assert!(error.contains(field), "{error}");
        assert!(!error.contains("private") && !error.contains("<shared-token>"));
    }
}

#[test]
fn discovery_plaintext_is_limited_to_explicit_local_hosts() {
    let config = |endpoint: &str| example("discovery").replace("https://box.example:443", endpoint);
    for endpoint in [
        "http://127.0.0.1:1",
        "http://[::1]:1/",
        "http://localhost:1",
        "http://LOCALHOST:1",
        "http://localhost",
        "https://[::1]:1",
    ] {
        load(&config(endpoint)).unwrap_or_else(|err| panic!("{endpoint}: {err}"));
    }
    for endpoint in [
        "http://127.0.0.2:8003",
        "http://127.1",
        "http://2130706433",
        "http://[0:0:0:0:0:0:0:1]",
        "http://[::ffff:127.0.0.1]",
        "http://[::]",
        "http://0.0.0.0",
        "http://192.168.1.1",
        "http://localhost.",
        "http://localhost.example",
        "http://dev.localhost",
        "http://%6cocalhost",
        "http://user@localhost",
        "http://@localhost",
        "http://localhost:",
        "http://localhost:0",
        "http://localhost/path/..",
        "http://localhost@other.example",
        "http://localhost/path",
        "http://localhost?query",
        "http://localhost#fragment",
        "ftp://localhost",
    ] {
        let err = load(&config(endpoint)).expect_err(endpoint);
        assert!(
            err.contains("endpoint") && !err.contains("<registration-token>"),
            "{err}"
        );
    }
    let local = config("http://127.0.0.1:1");
    for bad in [
        local.replace("<registration-token>", ""),
        local.replace("token = \"<registration-token>\"", ""),
    ] {
        assert!(load(&bad).unwrap_err().contains("token"));
    }
    let local_static = example("static")
        .replace("# token", "token")
        .replace("https://receiver.example", "http://localhost");
    assert!(load(&local_static).unwrap_err().contains("url"));
}

#[test]
fn reject_unrepresentable_grpc_deadlines() {
    let cfg = example("discovery").replace("https://box.example:443", "http://127.0.0.1:1");
    let huge = cfg.replace("5000", "9223372036854775807");
    assert!(load(&huge).unwrap_err().contains("timeout_ms"));
}
