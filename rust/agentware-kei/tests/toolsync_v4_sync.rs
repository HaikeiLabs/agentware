//! Sync-layer v4 tests: kei.tool-manifest/v4 is the only format sent to the
//! control plane, `sync_mode` is validated before any request, and a 2xx
//! counts as success only when the response acknowledges v4 through the
//! `X-Kei-Tool-Manifest-Schema` and `X-Kei-Supported-Tool-Manifest-Schemas`
//! headers. A missing acknowledgement is a sync error — never retried as v3.

use haikeilabs_agentware::toolspec::{self, HarnessExecutor, Route, ToolSpec};
use haikeilabs_agentware::toolsync::{self, Config, SyncError};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::Read;
use std::net::TcpStream;
use std::thread;
use std::time::Duration;

const V4_SCHEMA_HEADER: &str = "X-Kei-Tool-Manifest-Schema";
const V4_SUPPORTED_HEADER: &str = "X-Kei-Supported-Tool-Manifest-Schemas";
const V4_SUPPORTED: &str = "kei.tool-manifest/v2, kei.tool-manifest/v3, kei.tool-manifest/v4";

/// A one-shot local control plane: the first `responses.len()` connections
/// get one canned response each; later connections get a 500 so a retrying
/// client always gets a deterministic answer.
struct FakeControlPlane {
    addr: String,
    requests: std::sync::mpsc::Receiver<String>,
}

fn start(responses: Vec<String>) -> FakeControlPlane {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr").to_string();
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut canned = responses.into_iter();
        loop {
            let Ok((mut stream, _)) = listener.accept() else {
                break;
            };
            let reply = canned.next().unwrap_or_else(|| {
                http(
                    "HTTP/1.1 500 Internal Server Error",
                    &[],
                    "{\"error\":\"exhausted\"}",
                )
            });
            let request = read_request(&mut stream);
            let _ = tx.send(request);
            use std::io::Write;
            let _ = stream.write_all(reply.as_bytes());
        }
    });
    FakeControlPlane { addr, requests: rx }
}

/// Reads one request: headers plus a Content-Length delimited body.
fn read_request(stream: &mut TcpStream) -> String {
    let mut data = Vec::new();
    let mut buf = [0u8; 8192];
    loop {
        let n = stream.read(&mut buf).unwrap_or(0);
        if n == 0 {
            break;
        }
        data.extend_from_slice(&buf[..n]);
        if let Some(pos) = data.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&data[..pos]).to_ascii_lowercase();
            let length = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .and_then(|v| v.trim().parse::<usize>().ok())
                .unwrap_or(0);
            if data.len() >= pos + 4 + length {
                break;
            }
        }
    }
    String::from_utf8_lossy(&data).to_string()
}

fn http(status_line: &str, headers: &[(&str, &str)], body: &str) -> String {
    let mut out = format!("{status_line}\r\nConnection: close\r\n");
    for (name, value) in headers {
        out.push_str(&format!("{name}: {value}\r\n"));
    }
    out.push_str(&format!("Content-Length: {}\r\n\r\n", body.len()));
    out.push_str(body);
    out
}

impl FakeControlPlane {
    /// The first recorded request (blocks briefly).
    fn first_request(&self) -> String {
        self.requests
            .recv_timeout(Duration::from_secs(5))
            .expect("the client sent a request")
    }

    /// How many requests arrived so far.
    fn request_count(&self) -> usize {
        let mut n = 0;
        while self.requests.try_recv().is_ok() {
            n += 1;
        }
        n
    }
}

fn config(url: &str, attempts: usize) -> Config {
    let mut env = HashMap::new();
    env.insert(
        toolsync::CONTROL_PLANE_URL_ENV.to_string(),
        format!("http://{url}"),
    );
    env.insert(toolsync::TOKEN_ENV.to_string(), "test-token".to_string());
    let mut config = Config::from_env(&env).expect("config");
    config.attempts = attempts;
    config.backoff = Duration::from_millis(1);
    config
}

fn spec() -> ToolSpec {
    ToolSpec {
        name: "demo.read".into(),
        description: "Read a demo record".into(),
        parameters: None,
        service: "demo".into(),
        source: "demo".into(),
        operation_class: "read".into(),
        route: Route::HarnessExecutor(HarnessExecutor {
            executor: "demo".into(),
            registration: "demo.read".into(),
        }),
        required_capabilities: vec![],
        resource_types: vec![],
        enabled: Some(true),
        plan: None,
    }
}

fn acknowledged(counts: &Value) -> String {
    http(
        "HTTP/1.1 200 OK",
        &[
            (V4_SCHEMA_HEADER, toolspec::MANIFEST_SCHEMA_V4),
            (V4_SUPPORTED_HEADER, V4_SUPPORTED),
        ],
        &counts.to_string(),
    )
}

/// The request's method, path, headers and JSON body.
fn parts(request: &str) -> (String, Vec<String>, Value) {
    let (head, body) = request.split_once("\r\n\r\n").unwrap_or((request, ""));
    let mut lines = head.lines();
    let request_line = lines.next().unwrap_or_default().to_string();
    let headers = lines.map(str::to_ascii_lowercase).collect();
    let body = serde_json::from_str(body).unwrap_or(Value::Null);
    (request_line, headers, body)
}

/// sync_specs PUTs a v4 document with sync_mode replace and the v4 media
/// type on both Content-Type and Accept.
#[test]
fn sync_specs_sends_v4() {
    let server = start(vec![acknowledged(&json!({"created": 1}))]);
    let result = toolsync::sync_specs(&[spec()], &config(&server.addr, 1), true)
        .expect("v4 sync acknowledged");
    assert!(result.sent);
    assert_eq!(result.tool_count, 1);

    let (request_line, headers, body) = parts(&server.first_request());
    assert!(
        request_line.starts_with("PUT /api/v1/runtime/tools"),
        "{request_line}"
    );
    let media = toolsync::MANIFEST_MEDIA_TYPE;
    assert!(
        headers
            .iter()
            .any(|h| h.starts_with(&format!("content-type: {media}"))),
        "headers: {headers:?}"
    );
    assert!(
        headers
            .iter()
            .any(|h| h.starts_with(&format!("accept: {media}"))),
        "headers: {headers:?}"
    );
    assert_eq!(body["schema"], toolspec::MANIFEST_SCHEMA_V4);
    assert_eq!(body["sync_mode"], "replace");
    assert_eq!(body["tools"].as_array().map(Vec::len), Some(1));
}

#[test]
fn sync_sends_merge_mode() {
    let server = start(vec![acknowledged(&json!({}))]);
    let manifest =
        json!({"schema": toolspec::MANIFEST_SCHEMA_V4, "sync_mode": "merge", "tools": [{}]})
            .to_string();
    toolsync::sync(&manifest, &config(&server.addr, 1), true).expect("merge acknowledged");
    let (_, _, body) = parts(&server.first_request());
    assert_eq!(body["sync_mode"], "merge");
}

/// A bogus sync_mode is a local error before any request is sent.
#[test]
fn sync_rejects_bogus_sync_mode_before_any_request() {
    let server = start(vec![]);
    let manifest = json!({
        "schema": toolspec::MANIFEST_SCHEMA_V4,
        "sync_mode": "delete",
        "tools": [json!({})],
    })
    .to_string();
    let error = toolsync::sync(&manifest, &config(&server.addr, 3), true)
        .expect_err("bogus sync_mode must not be sent");
    assert_eq!(error.kind, "invalid_sync_mode");
    assert_eq!(server.request_count(), 0, "no request may be sent");
}

/// A v3 document is never sent: v4 is the only format.
#[test]
fn sync_rejects_v3_document() {
    let server = start(vec![]);
    let manifest = json!({
        "schema": toolspec::MANIFEST_SCHEMA_V3,
        "tools": [json!({
            "name": "demo.read",
            "description": "Read a demo record",
            "service": "demo",
            "source": "demo",
            "operation_class": "read",
            "route": {"harness_executor": {"executor": "demo", "registration": "demo.read"}},
        })],
    })
    .to_string();
    let error = toolsync::sync(&manifest, &config(&server.addr, 3), true)
        .expect_err("a v3 document must not be sent");
    assert_eq!(error.kind, "invalid_manifest");
    assert_eq!(server.request_count(), 0, "no request may be sent");
}

/// A 2xx without the v4 acknowledgement headers is a sync error, not a
/// success, and is not retried.
#[test]
fn sync_requires_v4_acknowledgement() {
    let server = start(vec![http("HTTP/1.1 200 OK", &[], "{\"created\":1}")]);
    let error = toolsync::sync_specs(&[spec()], &config(&server.addr, 3), true)
        .expect_err("an unacknowledged 2xx must fail");
    assert_eq!(error.kind, "v4_not_acknowledged");
    assert_eq!(server.request_count(), 1, "no retry after a missing ack");
}

/// The schema header alone is not enough: the supported-schemas header must
/// also list v4.
#[test]
fn sync_requires_v4_listed_as_supported() {
    let server = start(vec![http(
        "HTTP/1.1 200 OK",
        &[
            (V4_SCHEMA_HEADER, toolspec::MANIFEST_SCHEMA_V4),
            (
                V4_SUPPORTED_HEADER,
                "kei.tool-manifest/v2, kei.tool-manifest/v3",
            ),
        ],
        "{\"created\":1}",
    )]);
    let error = toolsync::sync_specs(&[spec()], &config(&server.addr, 1), true)
        .expect_err("v4 not listed as supported must fail");
    assert_eq!(error.kind, "v4_not_acknowledged");
    assert_eq!(server.request_count(), 1);
}

/// A wrong schema header is not an acknowledgement.
#[test]
fn sync_rejects_wrong_schema_acknowledgement() {
    let server = start(vec![http(
        "HTTP/1.1 200 OK",
        &[
            (V4_SCHEMA_HEADER, toolspec::MANIFEST_SCHEMA_V3),
            (V4_SUPPORTED_HEADER, V4_SUPPORTED),
        ],
        "{\"created\":1}",
    )]);
    let error = toolsync::sync_specs(&[spec()], &config(&server.addr, 1), true)
        .expect_err("a v3 acknowledgement must not satisfy a v4 send");
    assert_eq!(error.kind, "v4_not_acknowledged");
}

/// A transient failure is retried, then a v4-acknowledged 2xx succeeds.
#[test]
fn sync_retries_then_succeeds() {
    let server = start(vec![
        http("HTTP/1.1 500 Internal Server Error", &[], "{}"),
        acknowledged(&json!({"created": 1, "removed": 0})),
    ]);
    let result = toolsync::sync_specs(&[spec()], &config(&server.addr, 2), true)
        .expect("second attempt acknowledged");
    assert!(result.sent);
    assert_eq!(result.counts.get("created"), Some(&json!(1)));
    assert_eq!(server.request_count(), 2);
}

/// The SyncError is the crate's error type; kind is stable.
#[test]
fn sync_error_kind_is_stable() {
    let error = SyncError {
        kind: "invalid_sync_mode",
        message: "sync_mode must be replace or merge".into(),
    };
    assert_eq!(error.to_string(), "sync_mode must be replace or merge");
}

#[test]
fn model_parameters_are_omitted_from_manifest_and_sync() {
    let mut tool = spec();
    tool.parameters = Some(serde_json::from_value(json!({"type": "object"})).unwrap());
    let bytes = toolspec::marshal_manifest_v4(&[tool.clone()], "replace").expect("marshal");
    let doc: Value = serde_json::from_slice(&bytes).unwrap();
    assert!(doc["tools"][0].get("parameters").is_none());
    let server = start(vec![acknowledged(&json!({}))]);
    toolsync::sync_specs(&[tool], &config(&server.addr, 1), true).expect("sync");
    let (_, _, body) = parts(&server.first_request());
    assert!(body["tools"][0].get("parameters").is_none());
}

/// The caller's sync mode is what goes on the wire; merge keeps catalog tools
/// that are not in the manifest.
#[test]
fn sync_specs_with_mode_sends_the_callers_mode() {
    for mode in [toolspec::SYNC_MODE_REPLACE, toolspec::SYNC_MODE_MERGE] {
        let server = start(vec![acknowledged(&json!({}))]);
        toolsync::sync_specs_with_mode(&[spec()], &config(&server.addr, 1), true, mode)
            .expect("acknowledged");
        let (_, _, body) = parts(&server.first_request());
        assert_eq!(body["schema"], toolspec::MANIFEST_SCHEMA_V4);
        assert_eq!(body["sync_mode"], mode);
        assert_eq!(body["tools"][0]["name"], "demo.read");
    }
}

/// A mode typo must not fall back to replace, which removes tools.
#[test]
fn sync_specs_with_mode_rejects_a_bad_mode_before_any_request() {
    let server = start(vec![]);
    for mode in ["", "upsert", "Merge"] {
        let error = toolsync::sync_specs_with_mode(&[spec()], &config(&server.addr, 1), true, mode)
            .expect_err("bad mode");
        assert_eq!(error.kind, "invalid_sync_mode", "{mode:?}");
    }
    assert_eq!(server.request_count(), 0, "no request may be sent");
}

/// Merge does not relax the empty-manifest rule.
#[test]
fn sync_specs_with_mode_never_sends_an_empty_manifest() {
    let server = start(vec![]);
    let config = config(&server.addr, 1);
    let error = toolsync::sync_specs_with_mode(&[], &config, true, toolspec::SYNC_MODE_MERGE)
        .expect_err("tools were expected");
    assert_eq!(error.kind, "empty_manifest");
    let skipped = toolsync::sync_specs_with_mode(&[], &config, false, toolspec::SYNC_MODE_MERGE)
        .expect("nothing to send");
    assert!(!skipped.sent);
    assert_eq!(server.request_count(), 0, "no request may be sent");
}
