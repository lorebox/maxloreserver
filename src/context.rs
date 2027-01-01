use crate::v1::{self, InvokeRequest, Phase};
use lore_server::hooks::{HookContext, HookPoint};
use std::time::{SystemTime, UNIX_EPOCH};

pub fn point(p: HookPoint) -> v1::HookPoint {
    match p {
        HookPoint::BranchPush => v1::HookPoint::BranchPush,
        HookPoint::BranchCreate => v1::HookPoint::BranchCreate,
        HookPoint::BranchDelete => v1::HookPoint::BranchDelete,
        HookPoint::RepositoryCreate => v1::HookPoint::RepositoryCreate,
        HookPoint::Obliterate => v1::HookPoint::Obliterate,
    }
}

pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

pub fn map(ctx: &HookContext, phase: Phase) -> InvokeRequest {
    let meta = |key| ctx.get_metadata(key).map(str::to_owned);
    let flag = |key| ctx.get_metadata(key).and_then(|v| v.parse().ok());
    let mut req = InvokeRequest {
        version: 1,
        hook_point: point(ctx.hook_point()).into(),
        phase: phase.into(),
        correlation_id: ctx.correlation_id().into(),
        repository_id: ctx.repository().as_ref().to_vec(),
        actor: ctx
            .user()
            .filter(|s| !s.is_empty() && *s != "<unknown>")
            .map(str::to_owned),
        branch_id: ctx.branch().map(|id| id.as_ref().to_vec()),
        branch_name: meta("branch_name"),
        ..Default::default()
    };
    if phase == Phase::Post {
        req.occurred_at_ms = Some(now_ms());
        req.event_id = Some(uuid::Uuid::new_v4().to_string());
        req.revision_number = ctx.revision_number();
    }
    let hash = ctx.revision().map(|v| v.as_ref().to_vec());
    if phase == Phase::Response {
        req.final_revision = hash;
        req.repository_name = meta("repository_name");
        req.default_branch_name = meta("default_branch_name");
        req.is_default_branch = flag("is_default_branch");
    } else {
        // In Lore v0.16.1 the post context still contains the requested hash.
        req.requested_revision = hash;
        req.is_service_account = flag("is_service_account");
        req.client_ip = meta("client_ip");
    }
    req
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_operations_and_phases() {
        let mut count = 0;
        for &point in HookPoint::all() {
            for phase in [Phase::Pre, Phase::Post, Phase::Response] {
                if phase == Phase::Response && point != HookPoint::BranchPush {
                    continue;
                }
                let ctx = HookContext::builder()
                    .correlation_id("corr")
                    .hook_point(point)
                    .repository([1; 16].into())
                    .correlation_id("corr")
                    .build();
                let req = map(&ctx, phase);
                assert_eq!(req.version, 1);
                assert_eq!(format!("{:?}", req.hook_point()), format!("{point:?}"));
                assert_eq!(req.phase(), phase);
                assert_eq!(req.correlation_id, "corr");
                assert_eq!(req.repository_id, vec![1; 16]);
                assert_eq!(req.actor, None);
                assert_eq!(req.is_service_account, None);
                assert_eq!(req.event_id.is_some(), phase == Phase::Post);
                assert_eq!(req.occurred_at_ms.is_some(), phase == Phase::Post);
                if let Some(id) = req.event_id {
                    assert_eq!(uuid::Uuid::parse_str(&id).unwrap().get_version_num(), 4);
                    assert!(req.occurred_at_ms.unwrap() > 0);
                }
                count += 1;
            }
        }
        assert_eq!(count, 11);
    }

    #[test]
    fn subjects_and_legacy_fields() {
        for (actor, flag, expected) in [
            ("User", Some(false), Some("User")),
            ("lorebox", None, Some("lorebox")),
            ("svc", Some(true), Some("svc")),
            ("<unknown>", None, None),
            ("", None, None),
        ] {
            let mut b = HookContext::builder()
                .correlation_id("corr")
                .hook_point(HookPoint::BranchCreate)
                .repository(Default::default())
                .user(actor);
            if let Some(v) = flag {
                b = b.metadata("is_service_account", v.to_string());
            }
            let req = map(&b.build(), Phase::Pre);
            assert_eq!(req.actor.as_deref(), expected);
            assert_eq!(req.is_service_account, flag);
        }
    }

    #[test]
    fn push_keeps_source_values_without_lookup() {
        for written in [2, 3] {
            let ctx = |hash: u8| {
                HookContext::builder()
                    .correlation_id("corr")
                    .hook_point(HookPoint::BranchPush)
                    .repository([8; 16].into())
                    .branch([1; 16].into())
                    .revision([hash; 32].into())
                    .revision_number(42)
                    .metadata("branch_name", "main")
                    .build()
            };
            let pre = map(&ctx(2), Phase::Pre);
            assert_eq!(pre.requested_revision, Some(vec![2; 32]));
            assert_eq!(pre.revision_number, None);
            let post = map(&ctx(2), Phase::Post);
            assert_eq!(post.branch_id, Some(vec![1; 16]));
            assert_eq!(post.branch_name.as_deref(), Some("main"));
            assert_eq!(post.requested_revision, Some(vec![2; 32]));
            assert_eq!(post.revision_number, Some(42));
            assert_eq!(post.final_revision, None);
            let response = map(&ctx(written), Phase::Response);
            assert_eq!(response.final_revision, Some(vec![written; 32]));
            assert_eq!(response.requested_revision, None);
            assert_eq!(response.revision_number, None);
        }
    }
}
