use lore_server::server::server_main;
use lore_server::server_config::ServerConfig;

// The shell launcher calls this from the application directory. Use the
// same layered configuration as server_main, including environment overrides.
fn check_listener() -> anyhow::Result<()> {
    use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpStream};
    let environment = std::env::var("LORE_ENV").ok();
    let (settings, _) = lore_server::settings::Settings::load(Some("."), environment.as_deref())
        .map_err(|_| anyhow::anyhow!("Cannot load server configuration"))?;
    let grpc = settings
        .server
        .grpc
        .filter(|g| g.enabled)
        .ok_or_else(|| anyhow::anyhow!("Public gRPC listener is disabled"))?;
    let listener: SocketAddr = format!("{}:{}", grpc.host, grpc.port).parse()?;
    let mut addr = listener;
    if addr.ip().is_unspecified() {
        addr.set_ip(if addr.is_ipv4() {
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        } else {
            IpAddr::V6(Ipv6Addr::LOCALHOST)
        });
    }
    if TcpStream::connect_timeout(&addr, std::time::Duration::from_millis(100)).is_err() {
        std::process::exit(3);
    }
    println!("grpc-listener={listener}");
    Ok(())
}

#[cfg(windows)]
fn restore_console_interrupts() -> std::io::Result<()> {
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn SetConsoleCtrlHandler(handler: *const std::ffi::c_void, add: i32) -> i32;
    }

    // A launcher may ignore Ctrl+C and pass that flag to the server. Reset
    // it before Lore installs its signal handler, leaving the parent alone.
    // SAFETY: Windows accepts a null handler with FALSE to restore processing.
    if unsafe { SetConsoleCtrlHandler(std::ptr::null(), 0) } == 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

fn main() -> anyhow::Result<()> {
    let mut args = std::env::args_os().skip(1);
    let single = (args.len() == 1).then(|| args.next().unwrap());
    if single.as_deref() == Some(std::ffi::OsStr::new("--check-listener")) {
        return check_listener();
    }
    if single.is_some_and(|arg| arg == "--version" || arg == "-V") {
        println!(
            "MaxLoreServer {} / Lore {}",
            env!("APP_VERSION"),
            env!("LORE_BASELINE")
        );
        return Ok(());
    }
    #[cfg(windows)]
    restore_console_interrupts()?;

    let mut config = ServerConfig::default();
    config
        .hook_registration_callbacks
        .push(Box::new(|registry, _| {
            maxloreserver::register(registry);
        }));
    server_main(config)
}
