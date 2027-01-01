use crate::v1::Phase;
use lore_server::hooks::HookPoint;
use std::{
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    time::Duration,
};
use toml::Table;
use url::Url;

pub struct Config {
    pub managed: bool,
    pub timeout: Duration,
    pub allow_unavailable: bool,
    pub token: Option<String>,
    pub mode: Mode,
}

pub enum Mode {
    Static(Vec<Route>),
    Discovery(Url),
}

pub struct Route {
    pub point: HookPoint,
    pub phase: Phase,
    pub url: Url,
}

fn check_keys(table: &Table, allowed: &[&str]) -> Result<(), String> {
    if let Some(key) = table.keys().find(|key| !allowed.contains(&key.as_str())) {
        return Err(format!("unexpected field {key}"));
    }
    Ok(())
}

fn string<'a>(table: &'a Table, key: &str) -> Result<&'a str, String> {
    table
        .get(key)
        .and_then(toml::Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| format!("missing or invalid {key}"))
}

// Never use system name resolution for a plaintext registration token.
pub fn loopback_ips(host: &str) -> &'static [IpAddr] {
    const V4: IpAddr = IpAddr::V4(Ipv4Addr::LOCALHOST);
    const V6: IpAddr = IpAddr::V6(Ipv6Addr::LOCALHOST);
    match host {
        "127.0.0.1" => &[V4],
        "[::1]" => &[V6],
        "localhost" => &[V4, V6],
        _ => &[],
    }
}

fn address(table: &Table, key: &str) -> Result<Url, String> {
    let error = || format!("invalid {key}");
    let raw = string(table, key)?;
    let url = Url::parse(raw).map_err(|_| error())?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
        || (key == "endpoint" && (url.path() != "/" || url.query().is_some()))
    {
        return Err(error());
    }
    if key == "endpoint" && url.scheme() == "http" {
        // Check the original host too. URL parsing normalizes aliases like 127.1.
        let uri = raw.parse::<tonic::transport::Uri>().map_err(|_| error())?;
        let authority = uri.authority().ok_or_else(error)?;
        let host = url.host_str().ok_or_else(error)?;
        if loopback_ips(host).is_empty()
            || !authority.host().eq_ignore_ascii_case(host)
            || authority.as_str().contains('@')
            || authority.as_str().ends_with(':')
            || url.port() == Some(0)
            || uri.path() != "/"
        {
            return Err(error());
        }
    }
    Ok(url)
}

impl Route {
    fn parse(value: &toml::Value, tls: bool) -> Result<Self, String> {
        let table = value.as_table().ok_or("expected route table")?;
        check_keys(table, &["hook_point", "phase", "url"])?;
        let name = string(table, "hook_point")?;
        let point = HookPoint::all()
            .iter()
            .copied()
            .find(|p| format!("{p:?}") == name)
            .ok_or("invalid hook_point")?;
        let phase = match string(table, "phase")? {
            "pre" => Phase::Pre,
            "post" => Phase::Post,
            "response" if point == HookPoint::BranchPush => Phase::Response,
            _ => return Err("invalid phase for hook_point".into()),
        };
        let url = address(table, "url")?;
        if tls && url.scheme() != "https" {
            return Err("invalid url".into());
        }
        Ok(Self { point, phase, url })
    }
}

impl Config {
    pub fn parse(value: &toml::Value) -> Result<Self, String> {
        let table = value.as_table().ok_or("expected hook table")?;
        check_keys(
            table,
            &[
                "mode",
                "token",
                "timeout_ms",
                "managed_command_hooks",
                "pre_failure_policy",
                "routes",
                "endpoint",
            ],
        )?;
        let managed = match table.get("managed_command_hooks") {
            None => true,
            Some(v) => v.as_bool().ok_or("invalid managed_command_hooks")?,
        };
        let timeout = match table.get("timeout_ms") {
            None => Duration::from_secs(1),
            Some(v) => Duration::from_millis(
                v.as_integer()
                    .filter(|n| *n > 0)
                    .ok_or("invalid timeout_ms")? as u64,
            ),
        };
        let allow_unavailable = match table.get("pre_failure_policy").map(toml::Value::as_str) {
            None | Some(Some("deny")) => false,
            Some(Some("allow")) => true,
            _ => return Err("invalid pre_failure_policy".into()),
        };
        let token = if table.contains_key("token") {
            let token = string(table, "token")?;
            if !token.bytes().all(|b| b.is_ascii_graphic()) {
                return Err("invalid token".into());
            }
            Some(token.to_owned())
        } else {
            None
        };
        let mode = match string(table, "mode")? {
            "static" => {
                if table.contains_key("endpoint") {
                    return Err("endpoint conflicts with static mode".into());
                }
                let routes = table
                    .get("routes")
                    .and_then(toml::Value::as_array)
                    .filter(|routes| !routes.is_empty())
                    .ok_or("missing or empty routes")?;
                Mode::Static(
                    routes
                        .iter()
                        .enumerate()
                        .map(|(i, route)| {
                            Route::parse(route, token.is_some())
                                .map_err(|e| format!("routes[{i}]: {e}"))
                        })
                        .collect::<Result<_, _>>()?,
                )
            }
            "discovery" => {
                // grpc-timeout allows at most eight digits, even in hours.
                if timeout.as_secs() / 3600 > 99_999_999 {
                    return Err("invalid timeout_ms".into());
                }
                if table.contains_key("routes") {
                    return Err("routes conflict with discovery mode".into());
                }
                if token.is_none() {
                    return Err("missing token".into());
                }
                Mode::Discovery(address(table, "endpoint")?)
            }
            _ => return Err("invalid mode".into()),
        };
        Ok(Self {
            timeout,
            managed,
            allow_unavailable,
            token,
            mode,
        })
    }
}

#[test]
fn managed_switch_is_strict_and_defaults_on() {
    let mut value: toml::Value = toml::from_str(
        "mode='discovery'\nendpoint='http://127.0.0.1:8003'\ntoken='shared-private'",
    )
    .unwrap();
    assert!(Config::parse(&value).unwrap().managed);
    value
        .as_table_mut()
        .unwrap()
        .insert("managed_command_hooks".into(), false.into());
    assert!(!Config::parse(&value).unwrap().managed);
    value["managed_command_hooks"] = "false".into();
    assert!(Config::parse(&value).is_err());
}
