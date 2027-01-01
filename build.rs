fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=Cargo.toml");
    let manifest: toml::Value = toml::from_str(&std::fs::read_to_string("Cargo.toml")?)?;
    let tag = manifest["package"]["metadata"]["lore"]["tag"]
        .as_str()
        .ok_or("missing Lore tag")?;
    let rev = manifest["dependencies"]["lore-server"]["rev"]
        .as_str()
        .ok_or("missing Lore revision")?;
    println!("cargo:rustc-env=LORE_BASELINE={tag} ({rev})");
    println!("cargo:rustc-env=LORE_TAG={tag}");
    println!("cargo:rerun-if-env-changed=MAXLORESERVER_VERSION");
    let version =
        std::env::var("MAXLORESERVER_VERSION").unwrap_or_else(|_| format!("{tag}-dev.unknown"));
    println!("cargo:rustc-env=APP_VERSION={version}");

    let schema = "proto/maxloreserver/v1/hook.proto";
    println!("cargo:rerun-if-changed={schema}");
    tonic_prost_build::configure()
        .build_server(false)
        .compile_protos(&[schema], &["proto"])?;
    Ok(())
}
