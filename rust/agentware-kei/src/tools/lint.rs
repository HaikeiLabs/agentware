//! Manifest lint rules (port of `go/tools/lint.go`).

use serde_json::Value;
use std::collections::HashSet;

use crate::toolspec::{MANIFEST_SCHEMA_V4, decode_tool_v4, document_tools_v4};

/// Retired approval keys (Go `retiredKeys`).
const RETIRED_KEYS: [&str; 5] = [
    "allow",
    "approval",
    "approval_id",
    "approval_required",
    "requires_approval",
];

/// Go `resourceIdentifier` regex: `^[A-Za-z][A-Za-z0-9_.-]*$`.
fn is_resource_identifier(text: &str) -> bool {
    let mut chars = text.chars();
    match chars.next() {
        Some(first) if first.is_ascii_alphabetic() => {}
        _ => return false,
    }
    chars.all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '.' || c == '-')
}

/// Returns the v4 manifest rule diagnostics in stable (sorted) order. Every
/// rule of `toolspec::parse_manifest_v4` applies, so a manifest that lints
/// clean also loads; the linter adds the capability table, sort order and
/// retired-field rules. `capability_file` mirrors the Go variadic: `None`
/// resolves the default `fixtures/kei/connector-capabilities.v0.5.0.json`
/// table relative to the repository root.
pub fn lint_kei_tool_manifest(raw: &[u8], capability_file: Option<&str>) -> Vec<String> {
    let manifest: Value = match serde_json::from_slice(raw) {
        Ok(value) => value,
        Err(error) => return vec![format!("invalid JSON: {error}")],
    };
    if manifest.get("schema").and_then(Value::as_str) != Some(MANIFEST_SCHEMA_V4) {
        return vec![format!("schema must be {MANIFEST_SCHEMA_V4}")];
    }
    let tools = match document_tools_v4(&manifest) {
        Ok(tools) => tools,
        Err(error) => return vec![error.to_string()],
    };

    let capability_path = match capability_file {
        Some(path) => std::path::PathBuf::from(path),
        None => {
            // Go: fixtures/kei/... with a ../ fallback for its package
            // working directory; the Rust port resolves from the repository
            // root.
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .and_then(std::path::Path::parent)
                .expect("crate lives two levels below the repository root")
                .join("fixtures/kei/connector-capabilities.v0.5.0.json")
        }
    };
    let capability_data = match std::fs::read(&capability_path) {
        Ok(data) => data,
        Err(error) => {
            return vec![format!(
                "cannot read capability table: {}",
                io_error(&capability_path, &error)
            )];
        }
    };
    let caps: Value = match serde_json::from_slice(&capability_data) {
        Ok(value) => value,
        Err(_) => return vec!["invalid capability table".into()],
    };

    let mut errors: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut names: Vec<String> = Vec::new();

    for (index, tool) in tools.iter().enumerate() {
        let prefix = format!("tools[{index}]");
        let name = tool.get("name").and_then(Value::as_str).unwrap_or("");
        names.push(name.to_owned());
        if seen.contains(name) {
            errors.push(format!("duplicate tool name: {name}"));
        }
        seen.insert(name.to_owned());

        // The loader's own rules, including the connector plan.
        if let Err(error) = decode_tool_v4(tool, index) {
            errors.push(format!("{prefix} {error}"));
        }

        let source = tool.get("source").and_then(Value::as_str).unwrap_or("");
        if source.is_empty() {
            errors.push(format!("{prefix} is missing source"));
        }

        let route = tool.get("route").and_then(Value::as_object);
        let connector = route.and_then(|route| route.get("connector_binding"));
        let harness = route.and_then(|route| route.get("harness_executor"));
        let has_connector = connector.is_some();
        let has_harness = harness.is_some();
        if has_connector == has_harness {
            errors.push(format!(
                "{prefix} route must contain exactly one route kind"
            ));
        }
        if has_connector && lacks_identity(connector, "agent_id", "connector_id") {
            errors.push(format!(
                "{prefix} connector_binding requires agent_id and connector_id"
            ));
        }
        if has_harness && lacks_identity(harness, "executor", "registration") {
            errors.push(format!(
                "{prefix} harness_executor requires executor and registration"
            ));
        }

        let capabilities = tool.get("required_capabilities").and_then(Value::as_array);
        if has_connector && capabilities.is_none_or(|values| values.is_empty()) {
            errors.push(format!("{prefix} is missing required_capabilities"));
        } else if let Some(values) = capabilities {
            if has_connector {
                let mut capability_names: Vec<String> = Vec::with_capacity(values.len());
                for raw in values {
                    let capability = raw.as_str().unwrap_or("");
                    capability_names.push(capability.to_owned());
                    if !declares_capability(&caps, source, capability) {
                        errors.push(format!(
                            "{prefix} capability {capability:?} is not declared for source {source:?}"
                        ));
                    }
                }
                if !is_sorted(&capability_names) {
                    errors.push(format!("{prefix} required_capabilities are not sorted"));
                }
            }
        }

        let resources = tool.get("resource_types").and_then(Value::as_array);
        let mut resource_keys: Vec<String> = Vec::new();
        if let Some(resources) = resources {
            for value in resources {
                let item = value.as_object();
                let type_name = item
                    .and_then(|item| item.get("type"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let parent_name = item
                    .and_then(|item| item.get("parent_type"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                resource_keys.push(format!("{type_name}\0{parent_name}"));

                // Go checks "type" always (a missing key prints `<nil>`) and
                // "parent_type" only when present; both print `%v` of the
                // raw value.
                let type_value = item.and_then(|item| item.get("type"));
                if !is_resource_identifier(type_value.and_then(Value::as_str).unwrap_or("")) {
                    errors.push(format!(
                        "{prefix} invalid resource type type: {}",
                        type_value
                            .map(format_go_value)
                            .unwrap_or_else(|| "<nil>".into())
                    ));
                }
                if let Some(parent_value) = item.and_then(|item| item.get("parent_type")) {
                    if !is_resource_identifier(parent_value.as_str().unwrap_or("")) {
                        errors.push(format!(
                            "{prefix} invalid resource type parent_type: {}",
                            format_go_value(parent_value)
                        ));
                    }
                }
            }
        }
        if !is_sorted(&resource_keys) {
            errors.push(format!("{prefix} resource_types are not sorted"));
        }

        let operation_class = tool.get("operation_class").and_then(Value::as_str);
        if operation_class != Some("read") && operation_class != Some("write") {
            errors.push(format!("{prefix} operation_class must be read or write"));
        }

        if has_retired(tool) {
            errors.push(format!(
                "{prefix} contains allow or a retired approval field"
            ));
        }
    }

    if !is_sorted(&names) {
        errors.push("tools are not sorted by name".into());
    }
    errors.sort();
    errors
}

/// Go formats OS errors as `open <path>: <err>` through os.ReadFile.
fn io_error(path: &std::path::Path, error: &std::io::Error) -> String {
    format!("open {}: {}", path.display(), error)
}

/// Whether a route branch lacks either of its two identity strings.
fn lacks_identity(branch: Option<&Value>, first: &str, second: &str) -> bool {
    [first, second].iter().any(|key| {
        branch
            .and_then(|branch| branch.get(key))
            .and_then(Value::as_str)
            .is_none_or(str::is_empty)
    })
}

/// Whether the capability table declares `capability` for `source`.
fn declares_capability(caps: &Value, source: &str, capability: &str) -> bool {
    caps.get(source)
        .and_then(Value::as_array)
        .map(|values| {
            values
                .iter()
                .any(|value| value.as_str() == Some(capability))
        })
        .unwrap_or(false)
}

/// Go `sort.StringsAreSorted`.
fn is_sorted(values: &[String]) -> bool {
    values.windows(2).all(|window| window[0] <= window[1])
}

/// Formats a value like Go's `%v` for the diagnostic text.
fn format_go_value(value: &Value) -> String {
    match value {
        Value::Null => "<nil>".into(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

/// Go `hasRetired`: any key that is retired or contains "approval"
/// (case-insensitive), recursively; or a string value equal-fold "allow".
fn has_retired(value: &Value) -> bool {
    match value {
        Value::Object(map) => {
            for (key, child) in map {
                let lower = key.to_lowercase();
                if RETIRED_KEYS.contains(&lower.as_str()) || lower.contains("approval") {
                    return true;
                }
                if has_retired(child) {
                    return true;
                }
            }
            false
        }
        Value::Array(items) => items.iter().any(has_retired),
        Value::String(text) => text.eq_ignore_ascii_case("allow"),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fixture(relative: &str) -> std::path::PathBuf {
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(std::path::Path::parent)
            .expect("crate lives two levels below the repository root")
            .join("fixtures")
            .join(relative)
    }

    fn read_fixture(relative: &str) -> Value {
        serde_json::from_slice(&std::fs::read(fixture(relative)).expect("fixture")).expect("JSON")
    }

    fn lint(manifest: &Value) -> Vec<String> {
        let capabilities = fixture("kei/connector-capabilities.v0.5.0.json");
        lint_kei_tool_manifest(
            &serde_json::to_vec(manifest).unwrap(),
            Some(&capabilities.to_string_lossy()),
        )
    }

    /// The shared v4 fixture: a harness tool, then a connector tool.
    fn manifest() -> Value {
        read_fixture("kei/tool-manifest.v4.json")
    }

    fn assert_reports(errors: &[String], prefix: &str, text: &str) {
        assert!(
            errors
                .iter()
                .any(|error| error.starts_with(prefix) && error.contains(text)),
            "no {prefix:?} error containing {text:?} in {errors:?}"
        );
    }

    #[test]
    fn shared_v4_fixture_lints_clean() {
        assert_eq!(lint(&manifest()), Vec::<String>::new());
        assert_eq!(
            lint(&read_fixture(
                "toolspec/manifest-v4/valid/connector-plan.json"
            )),
            Vec::<String>::new()
        );
    }

    /// The SDK's own export must pass the SDK's own linter, whatever order
    /// the capabilities and resource types were registered in.
    #[test]
    fn registry_export_lints_clean() {
        let connector = manifest()["tools"][1].clone();
        let mut plan = connector["plan"].clone();
        let mut check = plan["operations"][0].clone();
        check["id"] = json!("get-check");
        check["capability"] = json!("check.read");
        check["resource"]["type"] = json!("check");
        plan["operations"].as_array_mut().unwrap().push(check);

        struct Issue;
        impl crate::tools::Tool for Issue {
            fn name(&self) -> &str {
                "github.get_issue"
            }
            fn description(&self) -> &str {
                "Fetch an issue"
            }
            fn execute(
                &self,
                _args: &serde_json::Map<String, Value>,
            ) -> Result<crate::tools::ToolResult, String> {
                Ok(Default::default())
            }
        }
        let resource = |name: &str| crate::tools::KeiResourceType {
            r#type: name.into(),
            parent_type: "repository".into(),
        };
        let mut registry = crate::tools::ToolRegistry::new();
        registry.register(
            std::sync::Arc::new(Issue),
            Some(crate::tools::KeiToolRegistration {
                service: "github".into(),
                source: "github".into(),
                operation_class: "read".into(),
                route: crate::tools::ToolRoute {
                    connector_binding: Some(crate::tools::ConnectorBindingRoute {
                        agent_id: "agent".into(),
                        connector_id: "connector".into(),
                    }),
                    harness_executor: None,
                },
                required_capabilities: Some(vec!["issue.read".into(), "check.read".into()]),
                resource_types: Some(vec![resource("issue"), resource("check")]),
                plan: Some(plan),
            }),
        );
        let raw = registry.export_kei_tool_manifest().expect("export");
        let document: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(
            document["tools"][0]["required_capabilities"],
            json!(["check.read", "issue.read"])
        );
        assert_eq!(lint(&document), Vec::<String>::new());
    }

    #[test]
    fn rejects_unsupported_schemas() {
        for schema in ["unsupported", "kei.tool-manifest/v3"] {
            assert_eq!(
                lint(&json!({"schema": schema, "tools": []})),
                vec!["schema must be kei.tool-manifest/v4"]
            );
        }
    }

    #[test]
    fn rejects_invalid_json() {
        let errors = lint_kei_tool_manifest(b"{not json", None);
        assert_eq!(errors.len(), 1);
        assert!(errors[0].starts_with("invalid JSON: "));
    }

    /// What the v4 parser rejects at the top level, the linter reports.
    #[test]
    fn reports_document_level_violations() {
        for (key, value, text) in [
            ("sync_mode", json!("upsert"), "invalid_sync_mode"),
            ("sync_mode", Value::Null, "invalid_sync_mode"),
            ("extra", json!(1), "unknown_field"),
            ("tools", json!("none"), "invalid_type"),
        ] {
            let mut document = manifest();
            document[key] = value;
            assert_reports(&lint(&document), "", text);
        }
        let mut document = manifest();
        document.as_object_mut().unwrap().remove("tools");
        assert_reports(&lint(&document), "", "missing_field");
    }

    #[test]
    fn reports_a_connector_tool_without_a_plan() {
        let mut document = manifest();
        document["tools"][1].as_object_mut().unwrap().remove("plan");
        let errors = lint(&document);
        assert_eq!(errors.len(), 1, "{errors:?}");
        assert_reports(&errors, "tools[1]", "plan");
    }

    #[test]
    fn reports_harness_tools_with_connector_only_fields() {
        let connector = manifest()["tools"][1].clone();
        for field in ["plan", "required_capabilities", "resource_types"] {
            let mut document = manifest();
            document["tools"][0][field] = connector[field].clone();
            let errors = lint(&document);
            assert_eq!(errors.len(), 1, "{errors:?}");
            assert_reports(&errors, "tools[0]", field);
        }
    }

    /// The linter runs the loader's rules, so nothing it passes fails to load.
    #[test]
    fn reports_every_shared_invalid_fixture() {
        let index = read_fixture("toolspec/manifest-v4/index.json");
        for case in index["invalid"].as_array().unwrap() {
            let input = case["input"].as_str().unwrap();
            let raw = std::fs::read(fixture("toolspec/manifest-v4").join(input)).unwrap();
            assert!(
                !lint_kei_tool_manifest(&raw, None).is_empty(),
                "{input} lints clean"
            );
        }
    }

    #[test]
    fn rejects_retired_approval_and_invalid_capability() {
        let mut document = manifest();
        let tool = &mut document["tools"][1];
        tool["required_capabilities"] = json!(["admin.raw_sql"]);
        tool["resource_types"] = json!([{"type": "repo:org/*"}]);
        tool["allow"] = json!(true);
        let errors = lint(&document);
        assert_reports(&errors, "tools[1]", "is not declared for source");
        assert_reports(&errors, "tools[1]", "invalid resource type");
        assert_reports(
            &errors,
            "tools[1]",
            "contains allow or a retired approval field",
        );
    }

    #[test]
    fn missing_or_empty_route_identity_is_reported() {
        for binding in [json!({}), json!({"agent_id": "", "connector_id": "c"})] {
            let mut document = manifest();
            document["tools"][1]["route"] = json!({"connector_binding": binding});
            assert_reports(
                &lint(&document),
                "tools[1]",
                "connector_binding requires agent_id and connector_id",
            );
        }
    }

    #[test]
    fn unsorted_tools_and_capabilities_are_reported() {
        let mut document = manifest();
        document["tools"].as_array_mut().unwrap().reverse();
        document["tools"][0]["required_capabilities"] = json!(["issue.write", "issue.read"]);
        let errors = lint(&document);
        assert_reports(&errors, "tools are not sorted by name", "");
        assert_reports(&errors, "tools[0]", "required_capabilities are not sorted");
    }

    #[test]
    fn retired_key_nested_in_the_plan_is_caught() {
        let mut document = manifest();
        document["tools"][1]["plan"]["operations"][0]["provider_input"] =
            json!({"requires_approval": false});
        assert_eq!(
            lint(&document),
            vec!["tools[1] contains allow or a retired approval field"]
        );
    }
}
