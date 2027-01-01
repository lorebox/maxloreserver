use maxloreserver::v1::{
    Decision, DiscoverRequest, HookPoint, InvokeRequest, Phase,
    hook_service_client::HookServiceClient, invoke_response::Result as Outcome,
};

#[tokio::test]
#[ignore = "requires the Go fixture launched by tests/interop.py"]
async fn go_server_accepts_rust_requests() {
    let endpoint = std::env::var("HOOK_TEST_SERVER").expect("Run via tests/interop.py");
    let mut client = HookServiceClient::connect(endpoint).await.unwrap();
    let selected = client
        .discover(DiscoverRequest {
            supported_versions: vec![1],
            managed: None,
            capabilities: vec![],
        })
        .await
        .unwrap()
        .into_inner();
    assert_eq!(selected.selected_version, 1);
    for phase in [Phase::Pre, Phase::Post, Phase::Response] {
        let request = InvokeRequest {
            version: 1,
            hook_point: HookPoint::BranchPush.into(),
            phase: phase.into(),
            event_id: (phase == Phase::Post).then(|| "event".to_owned()),
            ..Default::default()
        };
        let reply = client.invoke(request).await.unwrap().into_inner();
        match reply.result.unwrap() {
            Outcome::Pre(pre) => assert_eq!((phase, pre.decision()), (Phase::Pre, Decision::Allow)),
            Outcome::Post(post) => {
                assert_eq!((phase, post.event_id.as_str()), (Phase::Post, "event"))
            }
            Outcome::Response(response) => {
                assert_eq!((phase, response.message.as_str()), (Phase::Response, "ok"))
            }
        }
    }
}
