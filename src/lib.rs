mod config;
mod connection;
mod context;
mod delivery;
mod discovery;
mod hook;
mod logger;
mod managed;
mod static_routes;
pub mod v1 {
    tonic::include_proto!("maxloreserver.v1");
}

use lore_server::hooks::{Hook, HookError, HookFactory, HookRegistry};

const NAME: &str = "maxloreserver";

pub fn register(registry: &mut HookRegistry) {
    registry.register_hook(Box::new(Factory));
}

struct Factory;

impl HookFactory for Factory {
    fn name(&self) -> &'static str {
        NAME
    }

    fn create(&self, config: &toml::Value) -> Result<Box<dyn Hook>, HookError> {
        let parsed = config::Config::parse(config).map_err(|e| HookError::config_error(NAME, e))?;
        Ok(Box::new(hook::RepositoryHook::new(parsed)?))
    }
}
