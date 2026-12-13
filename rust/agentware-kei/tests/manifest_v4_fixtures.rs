//! Shared-fixture test for the kei.tool-manifest/v4 loader: walks
//! `fixtures/toolspec/manifest-v4/index.json` per that directory's README
//! (the loader contract) and records passing cases for the equal-coverage
//! gate, see `docs/testing.md`.

use haikeilabs_agentware::toolspec::{self, HarnessExecutor, Route, ToolSpec};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

/// Fixture path under `fixtures/`, as the conformance gate names it.
const FIXTURE: &str = "toolspec/manifest-v4/index.json";

/// Root of the shared manifest-v4 fixtures at the repository root.
fn fixtures_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .expect("repository root from CARGO_MANIFEST_DIR")
        .join("fixtures/toolspec/manifest-v4")
}

fn read_json(root: &Path, relative: &str) -> Value {
    let data = std::fs::read(root.join(relative))
        .unwrap_or_else(|error| panic!("read {relative}: {error}"));
    serde_json::from_slice(&data).unwrap_or_else(|error| panic!("parse {relative}: {error}"))
}

/// Appends one JSONL record for the equal-coverage gate
/// (`scripts/conformance/gate.py`); a no-op unless
/// AGENTWARE_CONFORMANCE_LOG is set. Called after a case's assertions, so
/// only passing cases are recorded.
fn record(section: &str, case: &str) {
    let Some(log) = std::env::var_os("AGENTWARE_CONFORMANCE_LOG") else {
        return;
    };
    let line = json!({"language": "rust", "fixture": FIXTURE, "section": section, "case": case});
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log)
        .unwrap_or_else(|error| panic!("open conformance log: {error}"));
    use std::io::Write;
    writeln!(file, "{line}").unwrap_or_else(|error| panic!("write conformance log: {error}"));
}

#[test]
fn manifest_v4_loader_fixtures() {
    let root = fixtures_root();
    let index = read_json(&root, "index.json");
    let valid = index["valid"].as_array().expect("valid cases in index");
    let invalid = index["invalid"].as_array().expect("invalid cases in index");
    assert!(
        !valid.is_empty() && !invalid.is_empty(),
        "index must list valid and invalid cases: valid={} invalid={}",
        valid.len(),
        invalid.len()
    );

    let mut failures = Vec::new();
    for case in valid {
        let name = case["name"].as_str().expect("case name");
        match run_valid_case(&root, case) {
            Ok(()) => record("valid", name),
            Err(message) => failures.push(format!("valid/{name}: {message}")),
        }
    }
    for case in invalid {
        let name = case["name"].as_str().expect("case name");
        match run_invalid_case(&root, case) {
            Ok(()) => record("invalid", name),
            Err(message) => failures.push(format!("invalid/{name}: {message}")),
        }
    }
    assert!(
        failures.is_empty(),
        "fixture failures:\n{}",
        failures.join("\n")
    );
}

/// A valid case: the loader accepts the input file, and marshalling the
/// parsed specs round-trips to the input document. The v4 fixtures carry no
/// expected/canonical files; the wire form is the input itself, with a
/// missing `sync_mode` read as the server default `replace`.
fn run_valid_case(root: &Path, case: &Value) -> Result<(), String> {
    let input = case["input"].as_str().expect("input path");
    let specs = toolspec::load_manifest_v4(root.join(input))
        .map_err(|error| format!("load_manifest_v4: {error}"))?;
    let data = std::fs::read(root.join(input)).map_err(|error| error.to_string())?;
    let parsed = toolspec::parse_manifest_v4(&data)
        .map_err(|error| format!("parse_manifest_v4: {error}"))?;
    if parsed != specs {
        return Err("load_manifest_v4 and parse_manifest_v4 disagree".to_owned());
    }

    let document = read_json(root, input);
    // The input document is the expected wire form, with a missing
    // `sync_mode` read as the server default `replace`.
    let mut want = document.clone();
    if want.get("sync_mode").is_none() {
        want["sync_mode"] = json!(toolspec::SYNC_MODE_REPLACE);
    }
    let got = normalized_document(&document, &specs)
        .map_err(|error| format!("marshal_manifest_v4: {error}"))?;
    if got != want {
        return Err(format!(
            "round trip differs from the input document\n got:  {}\n want: {}",
            serde_json::to_string(&got).unwrap_or_default(),
            serde_json::to_string(&want).unwrap_or_default()
        ));
    }
    Ok(())
}

/// Marshals the parsed specs with the document's sync mode (absent reads as
/// `replace`, the server default) so the round trip can be compared with the
/// input document.
fn normalized_document(document: &Value, specs: &[ToolSpec]) -> Result<Value, String> {
    let sync_mode = document
        .get("sync_mode")
        .and_then(Value::as_str)
        .unwrap_or("replace");
    let out = toolspec::marshal_manifest_v4(specs, sync_mode)?;
    serde_json::from_slice(&out).map_err(|error| error.to_string())
}

/// An invalid case: the loader rejects the input. The v4 loader contract does
/// not mandate error codes, so any rejection passes.
fn run_invalid_case(root: &Path, case: &Value) -> Result<(), String> {
    let data = std::fs::read(root.join(case["input"].as_str().expect("input path")))
        .map_err(|error| error.to_string())?;
    if toolspec::parse_manifest_v4(&data).is_ok() {
        return Err("parse_manifest_v4 accepted an invalid manifest".to_owned());
    }
    Ok(())
}

#[test]
fn connector_operation_requires_provider_input() {
    let mut doc = read_json(&fixtures_root(), "valid/connector-plan.json");
    doc["tools"][0]["plan"]["operations"][0]
        .as_object_mut()
        .unwrap()
        .remove("provider_input");
    let err = toolspec::parse_manifest_v4(&serde_json::to_vec(&doc).unwrap()).unwrap_err();
    assert_eq!(err.code(), Some(toolspec::CODE_INVALID_PLAN));
}

#[test]
fn resource_template_rejects_stray_braces() {
    for template in [
        "repos/{parent.id}/issues/{resource.id}/{",
        "repos/{parent.id}/issues/{resource.id}/}",
    ] {
        let mut doc = read_json(&fixtures_root(), "valid/connector-plan.json");
        doc["tools"][0]["plan"]["operations"][0]["provider_resource_template"] = json!(template);
        let err = toolspec::parse_manifest_v4(&serde_json::to_vec(&doc).unwrap()).unwrap_err();
        assert_eq!(err.code(), Some(toolspec::CODE_INVALID_PLAN), "{template}");
    }
}

/// `maxItems` is an integer between 0 and 256.
#[test]
fn array_schemas_need_an_integer_max_items() {
    for (max_items, accepted) in [
        (json!(0), true),
        (json!(256), true),
        (json!(257), false),
        (json!(-1), false),
        (json!(1.5), false),
        (json!(true), false),
    ] {
        let mut doc = read_json(&fixtures_root(), "valid/connector-plan.json");
        doc["tools"][0]["plan"]["args_schema"]["properties"]["labels"] =
            json!({"type": "array", "maxItems": max_items, "items": {"type": "string"}});
        let parsed = toolspec::parse_manifest_v4(&serde_json::to_vec(&doc).unwrap());
        assert_eq!(parsed.is_ok(), accepted, "maxItems {max_items}");
    }
}

/// A v4 rejection must not be reported as a v3 one.
#[test]
fn v4_rejection_message_does_not_name_v3() {
    let error = toolspec::parse_manifest_v4(b"[]").unwrap_err();
    assert_eq!(error.to_string(), "tool manifest: invalid_type");
}

/// A harness spec with a plan is rejected, not sent without the plan.
#[test]
fn marshal_rejects_a_harness_spec_with_a_plan() {
    let connector = toolspec::load_manifest_v4(fixtures_root().join("valid/connector-plan.json"))
        .expect("fixture")
        .remove(0);
    let harness = ToolSpec {
        route: Route::HarnessExecutor(HarnessExecutor {
            executor: "demo".into(),
            registration: "demo.read".into(),
        }),
        required_capabilities: vec![],
        resource_types: vec![],
        ..connector.clone()
    };
    for error in [
        toolspec::marshal_manifest_v4(std::slice::from_ref(&harness), toolspec::SYNC_MODE_REPLACE)
            .unwrap_err(),
        harness.to_wire_v4().unwrap_err(),
    ] {
        assert!(error.contains("plan"), "{error}");
    }

    // to_wire_v4 applies the loader's rules too, so its output always loads.
    let unplanned = ToolSpec {
        plan: None,
        ..connector
    };
    assert!(unplanned.to_wire_v4().unwrap_err().contains("plan"));
}
