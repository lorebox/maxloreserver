use crate::{
    hook::{Backend, Failure, Reply, Result},
    v1::{InvokeRequest, Phase},
};
use serde_json::{Value, json};
use tokio::time::Instant;
use url::Url;

pub fn body(r: &InvokeRequest) -> Value {
    let mut data = json!({
        "version": r.version,
        "hook_point": format!("{:?}", r.hook_point()),
        "phase": format!("{:?}", r.phase()).to_ascii_lowercase(),
        "correlation_id": r.correlation_id,
        "repository_id": hex::encode(&r.repository_id),
        "actor": r.actor,
        "event_id": r.event_id,
        "occurred_at_ms": r.occurred_at_ms,
        "branch_id": r.branch_id.as_ref().map(hex::encode),
        "branch_name": r.branch_name,
        "requested_revision": r.requested_revision.as_ref().map(hex::encode),
        "final_revision": r.final_revision.as_ref().map(hex::encode),
        "revision_number": r.revision_number,
        "is_service_account": r.is_service_account,
        "client_ip": r.client_ip,
        "repository_name": r.repository_name,
        "default_branch_name": r.default_branch_name,
        "is_default_branch": r.is_default_branch
    });
    data.as_object_mut().unwrap().retain(|_, v| !v.is_null());
    data
}

pub struct Http {
    pub client: reqwest::Client,
    pub url: Url,
    pub token: Option<String>,
}

#[async_trait::async_trait]
impl Backend for Http {
    fn size(&self, r: &InvokeRequest) -> usize {
        body(r).to_string().len()
    }

    async fn invoke(&self, r: &InvokeRequest, deadline: Instant) -> Result {
        let mut req = self.client.post(self.url.clone()).json(&body(r));
        if let Some(token) = &self.token {
            req = req.bearer_auth(token);
        }
        // timeout_at polls its inner future once even after the deadline.
        if Instant::now() >= deadline {
            return Err(Failure::Unavailable("timeout"));
        }
        let mut reply = req.send().await.map_err(|e| {
            if crate::hook::tls_error(&e) {
                Failure::Retry("certificate")
            } else if e.is_connect() || e.is_timeout() || r.phase() == Phase::Post {
                Failure::Unavailable("transport")
            } else {
                Failure::Retry("invalid_http")
            }
        })?;
        match reply.status().as_u16() {
            200..=299 if r.phase() == Phase::Post => return Ok(Reply::Confirmed),
            200..=299 => {}
            500..=599 => return Err(Failure::Unavailable("http_5xx")),
            401 | 403 => return Err(Failure::Permanent("authentication")),
            408 | 429 => return Err(Failure::Retry("http_busy")),
            _ => return Err(Failure::Permanent("http_rejected")),
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = reply
            .chunk()
            .await
            .map_err(|_| Failure::Retry("invalid_body"))?
        {
            if bytes.len() + chunk.len() > 4 * 1024 * 1024 {
                return Err(Failure::Retry("oversize_reply"));
            }
            bytes.extend_from_slice(&chunk);
        }
        let data: Value =
            serde_json::from_slice(&bytes).map_err(|_| Failure::Retry("invalid_json"))?;
        let message = data
            .get("message")
            .map(|v| v.as_str().ok_or(Failure::Retry("invalid_message")))
            .transpose()?;
        match (r.phase(), data["decision"].as_str(), message) {
            (Phase::Pre, Some("allow"), _) => Ok(Reply::Allow),
            (Phase::Pre, Some("deny"), reason) => {
                Ok(Reply::Deny(reason.unwrap_or("denied").to_owned()))
            }
            (Phase::Response, _, Some(text)) => Ok(Reply::Message(text.to_owned())),
            _ => Err(Failure::Retry("invalid_response")),
        }
    }
}

#[cfg(test)]
#[tokio::test]
async fn expired_phase_does_not_start_an_http_request() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let route = Http {
        client: reqwest::Client::new(),
        url: Url::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap(),
        token: None,
    };
    let request = InvokeRequest {
        phase: Phase::Pre.into(),
        ..Default::default()
    };
    let result = tokio::time::timeout(
        std::time::Duration::from_millis(150),
        route.invoke(&request, Instant::now()),
    )
    .await;
    assert_eq!(result.unwrap(), Err(Failure::Unavailable("timeout")));
}
