use lore_server::hooks::{HookPoint, HookRegistry, HookSettings};
use std::collections::HashMap;

#[test]
fn registered_factory_can_be_enabled_by_lore() {
    let mut registry = HookRegistry::new();
    maxloreserver::register(&mut registry);
    let settings: HashMap<String, HookSettings> = toml::from_str(
        r#"
        [maxloreserver]
        enabled = true
        mode = "static"

        [[maxloreserver.routes]]
        hook_point = "BranchPush"
        phase = "post"
        url = "http://127.0.0.1:8080/push"
        "#,
    )
    .unwrap();
    let hooks = registry.create_enabled_hooks(&settings).unwrap();
    assert_eq!(hooks.len(), 1);
    assert_eq!(hooks[0].1.name(), "maxloreserver");
    assert!(hooks[0].1.hook_points().contains(&HookPoint::BranchPush));
}

#[test]
fn distribution_exposes_the_lore_server_cli() {
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_loreserver"))
        .arg("--help")
        .output()
        .unwrap();
    assert!(output.status.success());
    assert!(
        String::from_utf8(output.stdout)
            .unwrap()
            .contains("--config")
    );
}
