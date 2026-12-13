//! The tool registry and Kei tool-manifest v4 export (port of
//! `go/tools/registry.go`).

use std::collections::HashMap;
use std::sync::Arc;

use serde_json::{Map, Value};

use super::tool::{KeiResourceType, Tool};
use crate::toolspec::{
    ConnectorBinding, HarnessExecutor, Route, SYNC_MODE_REPLACE, ToolSpec, marshal_manifest_v4,
};

/// A registered tool with optional trusted route metadata (Go `ToolRegistry`;
/// the maps are keyed by tool name).
#[derive(Default)]
pub struct ToolRegistry {
    tools: HashMap<String, Arc<dyn Tool>>,
    registrations: HashMap<String, KeiToolRegistration>,
}

impl ToolRegistry {
    /// Go `NewToolRegistry`.
    pub fn new() -> Self {
        Self::default()
    }

    /// Associates optional trusted route metadata with the same entry used
    /// for dispatch (Go `Register`): the tool replaces any previous entry
    /// under its name and a stale registration is deleted first.
    pub fn register(&mut self, tool: Arc<dyn Tool>, registration: Option<KeiToolRegistration>) {
        let name = tool.name().to_owned();
        self.tools.insert(name.clone(), tool);
        self.registrations.remove(&name);
        if let Some(registration) = registration {
            self.registrations.insert(name, registration);
        }
    }

    /// Trusted operation class used to construct authorization inputs.
    pub fn registered_action(&self, name: &str) -> Option<&str> {
        self.registrations
            .get(name)
            .map(|registration| registration.operation_class.as_str())
    }

    /// Snapshot the trusted actions for evaluator configuration.
    pub fn registered_actions(&self) -> HashMap<String, String> {
        self.registrations
            .iter()
            .map(|(name, registration)| (name.clone(), registration.operation_class.clone()))
            .collect()
    }

    /// Go `Get`.
    pub fn get(&self, name: &str) -> Option<Arc<dyn Tool>> {
        self.tools.get(name).cloned()
    }

    /// All tools, sorted by name (Go `All`).
    pub fn all(&self) -> Vec<Arc<dyn Tool>> {
        self.names()
            .into_iter()
            .filter_map(|name| self.tools.get(&name).cloned())
            .collect()
    }

    /// Sorted tool names (Go `Names`).
    pub fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = self.tools.keys().cloned().collect();
        names.sort();
        names
    }

    /// Input schemas of extended tools only (Go `Schemas`).
    pub fn schemas(&self) -> HashMap<String, Map<String, Value>> {
        let mut schemas = HashMap::new();
        for tool in self.tools.values() {
            if let Some(extended) = tool.as_extended() {
                if let Some(schema) = extended.input_schema() {
                    schemas.insert(tool.name().to_owned(), schema);
                }
            }
        }
        schemas
    }

    /// Exports the registered tool routes as an indented v4 manifest in
    /// replace mode, with tools, capabilities and resource types sorted. A
    /// registration that is not a valid v4 entry is an error, such as a
    /// connector tool without a plan. To merge instead, build `ToolSpec`
    /// values and use `toolsync::sync_specs_with_mode`.
    pub fn export_kei_tool_manifest(&self) -> Result<Vec<u8>, String> {
        let mut names: Vec<&String> = self.registrations.keys().collect();
        names.sort();

        let mut specs = Vec::with_capacity(names.len());
        for name in names {
            let registration = &self.registrations[name];
            let route = match (
                registration.route.connector_binding.as_ref(),
                registration.route.harness_executor.as_ref(),
            ) {
                (Some(connector), None) => Route::ConnectorBinding(ConnectorBinding {
                    agent_id: connector.agent_id.clone(),
                    connector_id: connector.connector_id.clone(),
                }),
                (None, Some(harness)) => Route::HarnessExecutor(HarnessExecutor {
                    executor: harness.executor.clone(),
                    registration: harness.registration.clone(),
                }),
                _ => return Err("route must contain exactly one branch".into()),
            };
            if registration.route.harness_executor.is_some()
                && (registration.required_capabilities.is_some()
                    || registration.resource_types.is_some()
                    || registration.plan.is_some())
            {
                return Err("harness route omits connector-only fields".into());
            }
            let mut required_capabilities = registration
                .required_capabilities
                .clone()
                .unwrap_or_default();
            required_capabilities.sort();
            let mut resource_types = registration.resource_types.clone().unwrap_or_default();
            resource_types.sort();
            let resource_types = resource_types
                .iter()
                .map(|resource_type| crate::toolspec::ResourceType {
                    r#type: resource_type.r#type.clone(),
                    parent_type: if resource_type.parent_type.is_empty() {
                        None
                    } else {
                        Some(resource_type.parent_type.clone())
                    },
                })
                .collect();
            specs.push(ToolSpec {
                name: name.clone(),
                description: self
                    .tools
                    .get(name)
                    .expect("registration implies a registered tool")
                    .description()
                    .to_owned(),
                parameters: None,
                service: registration.service.clone(),
                source: registration.source.clone(),
                operation_class: registration.operation_class.clone(),
                route,
                required_capabilities,
                resource_types,
                enabled: Some(true),
                plan: registration.plan.clone(),
            });
        }
        let manifest = marshal_manifest_v4(&specs, SYNC_MODE_REPLACE)?;
        let document: Value =
            serde_json::from_slice(&manifest).map_err(|error| error.to_string())?;
        serde_json::to_vec_pretty(&document).map_err(|error| error.to_string())
    }
}

/// Trusted route metadata stored alongside a dispatch entry (Go
/// `KeiToolRegistration`). The capability and resource fields mirror Go's
/// nilable slices: `None` is Go's nil (harness routes must have nil), while
/// an empty `Some` is an explicitly empty slice.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct KeiToolRegistration {
    pub service: String,
    pub source: String,
    pub operation_class: String,
    pub route: ToolRoute,
    pub required_capabilities: Option<Vec<String>>,
    pub resource_types: Option<Vec<KeiResourceType>>,
    /// The connector plan (Go `Plan map[string]any`): absent on harness
    /// tools, carried unchanged for connector tools and validated by the
    /// v4 manifest decoder.
    pub plan: Option<Value>,
}

/// Exactly one branch is set (Go `ToolRoute`).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ToolRoute {
    pub connector_binding: Option<ConnectorBindingRoute>,
    pub harness_executor: Option<HarnessExecutorRoute>,
}

/// Go `ConnectorBindingRoute`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ConnectorBindingRoute {
    /// Go field `AgentID`.
    pub agent_id: String,
    /// Go field `ConnectorID`.
    pub connector_id: String,
}

/// Go `HarnessExecutorRoute`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct HarnessExecutorRoute {
    pub executor: String,
    pub registration: String,
}

/// Sorted resource types: by type, then parent type (Go's sort.Slice).
impl Ord for KeiResourceType {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.r#type
            .cmp(&other.r#type)
            .then_with(|| self.parent_type.cmp(&other.parent_type))
    }
}

impl PartialOrd for KeiResourceType {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tools::result::ToolResult;
    use crate::tools::tool::{ExtendedTool, Tool, ToolExample};
    use serde_json::json;

    struct TestTool {
        name: String,
        description: String,
    }
    impl Tool for TestTool {
        fn name(&self) -> &str {
            &self.name
        }
        fn description(&self) -> &str {
            &self.description
        }
        fn execute(&self, _args: &Map<String, Value>) -> Result<ToolResult, String> {
            Ok(ToolResult {
                success: true,
                ..Default::default()
            })
        }
    }

    struct TestExtendedTool {
        inner: TestTool,
    }
    impl Tool for TestExtendedTool {
        fn name(&self) -> &str {
            self.inner.name()
        }
        fn description(&self) -> &str {
            self.inner.description()
        }
        fn execute(&self, args: &Map<String, Value>) -> Result<ToolResult, String> {
            self.inner.execute(args)
        }
        fn as_extended(&self) -> Option<&dyn ExtendedTool> {
            Some(self)
        }
    }
    impl ExtendedTool for TestExtendedTool {
        fn input_schema(&self) -> Option<Map<String, Value>> {
            Some(serde_json::from_value(json!({"type": "object"})).unwrap())
        }
        fn examples(&self) -> Vec<ToolExample> {
            Vec::new()
        }
    }

    fn plain(name: &str, description: &str) -> Arc<dyn Tool> {
        Arc::new(TestTool {
            name: name.into(),
            description: description.into(),
        })
    }

    fn connector_registration() -> KeiToolRegistration {
        KeiToolRegistration {
            service: "github".into(),
            source: "github".into(),
            operation_class: "read".into(),
            route: ToolRoute {
                connector_binding: Some(ConnectorBindingRoute {
                    agent_id: "11111111-1111-4111-8111-111111111111".into(),
                    connector_id: "22222222-2222-4222-8222-222222222222".into(),
                }),
                harness_executor: None,
            },
            required_capabilities: Some(vec!["issue.read".into()]),
            resource_types: Some(vec![KeiResourceType {
                r#type: "issue".into(),
                parent_type: "repository".into(),
            }]),
            plan: Some(fixture()["tools"][1]["plan"].clone()),
        }
    }

    fn harness_registration() -> KeiToolRegistration {
        KeiToolRegistration {
            service: "codex".into(),
            source: "codex".into(),
            operation_class: "write".into(),
            route: ToolRoute {
                connector_binding: None,
                harness_executor: Some(HarnessExecutorRoute {
                    executor: "codex".into(),
                    registration: "codex.shell".into(),
                }),
            },
            ..Default::default()
        }
    }

    fn fixture_text() -> String {
        let fixture_path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(std::path::Path::parent)
            .expect("crate lives two levels below the repository root")
            .join("fixtures/kei/tool-manifest.v4.json");
        std::fs::read_to_string(&fixture_path).expect("fixture")
    }

    fn fixture() -> Value {
        serde_json::from_str(&fixture_text()).expect("fixture JSON")
    }

    /// Exports one tool, `t`, with this registration.
    fn export_one(registration: KeiToolRegistration) -> Result<Vec<u8>, String> {
        let mut registry = ToolRegistry::new();
        registry.register(plain("t", "T"), Some(registration));
        registry.export_kei_tool_manifest()
    }

    #[test]
    fn schemas_only_for_extended_tools() {
        let mut registry = ToolRegistry::new();
        registry.register(plain("basic_tool", "Basic"), None);
        registry.register(
            Arc::new(TestExtendedTool {
                inner: TestTool {
                    name: "extended_tool".into(),
                    description: "Extended".into(),
                },
            }),
            None,
        );

        let schemas = registry.schemas();
        assert_eq!(schemas.len(), 1);
        assert_eq!(schemas["extended_tool"]["type"], json!("object"));
        assert!(!schemas.contains_key("basic_tool"));
    }

    /// The exported manifest is a v4 document in replace mode (Go
    /// TestExportKeiToolManifestV4).
    #[test]
    fn export_v4_harness_tool() {
        let mut registry = ToolRegistry::new();
        registry.register(
            plain("local.echo", "Echo"),
            Some(harness_registration_for("local.echo", "Echo")),
        );

        let manifest: Value =
            serde_json::from_slice(&registry.export_kei_tool_manifest().expect("export")).unwrap();
        assert_eq!(manifest["schema"], json!("kei.tool-manifest/v4"));
        assert_eq!(manifest["sync_mode"], json!("replace"));
        assert_eq!(manifest["tools"].as_array().unwrap().len(), 1);
    }

    /// Connector routes require a plan (Go
    /// TestExportKeiToolManifestRejectsConnectorWithoutPlan).
    #[test]
    fn export_rejects_connector_without_plan() {
        assert!(export_one(connector_registration()).is_ok());
        let error = export_one(KeiToolRegistration {
            plan: None,
            ..connector_registration()
        })
        .unwrap_err();
        assert!(error.contains("plan"), "{error}");
    }

    /// The exported manifest must be byte-identical to the shared fixture.
    #[test]
    fn export_matches_shared_fixture_bytes() {
        let mut registry = ToolRegistry::new();
        registry.register(
            plain(
                "github.get_issue",
                "Fetch an issue from a GitHub repository",
            ),
            Some(connector_registration()),
        );
        registry.register(
            plain("codex.shell", "Run a local harness action"),
            Some(harness_registration()),
        );
        let manifest = registry.export_kei_tool_manifest().expect("export");
        assert_eq!(
            String::from_utf8(manifest).unwrap().trim(),
            fixture_text().trim(),
            "serialized manifest differs from shared fixture"
        );
    }

    /// Registering a connector route keeps the local dispatch handler and
    /// exports only the connector branch.
    #[test]
    fn connector_route_wins_over_local_dispatch() {
        let mut registry = ToolRegistry::new();
        registry.register(plain("codex.shell", "Shell"), Some(harness_registration()));
        registry.register(
            plain("github.get_issue", "Get issue"),
            Some(connector_registration()),
        );
        let manifest: Value =
            serde_json::from_slice(&registry.export_kei_tool_manifest().unwrap()).unwrap();
        assert!(registry.get("github.get_issue").is_some());

        let harness = &manifest["tools"][0];
        assert!(harness.get("required_capabilities").is_none());
        assert!(harness.get("resource_types").is_none());
        assert!(harness.get("plan").is_none());

        let connector = &manifest["tools"][1];
        assert!(connector["route"].get("harness_executor").is_none());
        assert!(connector["route"].get("connector_binding").is_some());
    }

    /// An empty parent type is omitted from the manifest.
    #[test]
    fn export_omits_empty_parent_type() {
        let mut registration = connector_registration();
        registration.resource_types.as_mut().unwrap()[0].parent_type = String::new();
        let operation = &mut registration.plan.as_mut().unwrap()["operations"][0];
        operation["resource"]
            .as_object_mut()
            .unwrap()
            .remove("parent");
        operation["provider_resource_template"] = json!("issues/{resource.id}");
        let manifest: Value = serde_json::from_slice(&export_one(registration).unwrap()).unwrap();
        assert_eq!(
            manifest["tools"][0]["resource_types"],
            json!([{"type": "issue"}])
        );
    }

    /// Connector-only fields on a harness route are an error, even empty
    /// ones: dropping them would hide a wrong registration.
    #[test]
    fn export_rejects_harness_route_with_connector_fields() {
        let connector = connector_registration();
        for registration in [
            KeiToolRegistration {
                required_capabilities: Some(vec!["cap".into()]),
                ..harness_registration()
            },
            KeiToolRegistration {
                required_capabilities: Some(vec![]),
                ..harness_registration()
            },
            KeiToolRegistration {
                resource_types: Some(vec![]),
                ..harness_registration()
            },
            KeiToolRegistration {
                plan: connector.plan.clone(),
                ..harness_registration()
            },
        ] {
            let error = export_one(registration.clone()).expect_err("connector-only field");
            assert_eq!(
                error, "harness route omits connector-only fields",
                "{registration:?}"
            );
        }
    }

    /// v4 allows an empty description, so a tool without one still exports.
    #[test]
    fn export_accepts_an_empty_description() {
        let mut registry = ToolRegistry::new();
        registry.register(plain("codex.shell", ""), Some(harness_registration()));
        let manifest = registry.export_kei_tool_manifest().expect("export");
        let specs = crate::toolspec::parse_manifest_v4(&manifest).expect("parse");
        assert_eq!(specs[0].description, "");
    }

    /// The plan round-trips through the export (Go TestExportConnectorPlan):
    /// the fixture's connector tool is re-registered with its plan and the
    /// exported manifest must parse back to the same plan.
    #[test]
    fn export_carries_connector_plan() {
        let fixture_path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(std::path::Path::parent)
            .expect("crate lives two levels below the repository root")
            .join("fixtures/toolspec/manifest-v4/valid/connector-plan.json");
        let data = std::fs::read(&fixture_path).expect("fixture");
        let specs = crate::toolspec::parse_manifest_v4(&data).expect("parse");
        let spec = &specs[0];
        let crate::toolspec::Route::ConnectorBinding(binding) = &spec.route else {
            panic!("connector route expected");
        };
        let mut registry = ToolRegistry::new();
        registry.register(
            plain(&spec.name, &spec.description),
            Some(KeiToolRegistration {
                service: spec.service.clone(),
                source: spec.source.clone(),
                operation_class: spec.operation_class.clone(),
                route: ToolRoute {
                    connector_binding: Some(ConnectorBindingRoute {
                        agent_id: binding.agent_id.clone(),
                        connector_id: binding.connector_id.clone(),
                    }),
                    harness_executor: None,
                },
                required_capabilities: Some(spec.required_capabilities.clone()),
                resource_types: Some(vec![KeiResourceType {
                    r#type: "issue".into(),
                    parent_type: "repository".into(),
                }]),
                plan: spec.plan.clone(),
            }),
        );

        let raw = registry.export_kei_tool_manifest().expect("export");
        let got = crate::toolspec::parse_manifest_v4(&raw).expect("parse");
        assert_eq!(got[0].plan, spec.plan);
    }

    /// A tool registered without a Kei registration is not exported (Go
    /// TestExportKeiToolManifestExcludesUnregisteredTool).
    #[test]
    fn export_excludes_unregistered_tool() {
        let mut registry = ToolRegistry::new();
        registry.register(
            plain("local.echo", "Echo"),
            Some(harness_registration_for("local.echo", "Echo")),
        );
        registry.register(plain("local.hidden", "Not registered with Kei"), None);

        let raw = registry.export_kei_tool_manifest().expect("export");
        let got = crate::toolspec::parse_manifest_v4(&raw).expect("parse");
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].name, "local.echo");
    }

    /// An empty registry exports an empty v4 document (Go
    /// TestExportKeiToolManifestEmptyRegistry).
    #[test]
    fn export_empty_registry() {
        let registry = ToolRegistry::new();
        let manifest: Value =
            serde_json::from_slice(&registry.export_kei_tool_manifest().expect("export")).unwrap();
        assert_eq!(manifest["schema"], json!("kei.tool-manifest/v4"));
        assert_eq!(manifest["sync_mode"], json!("replace"));
        assert_eq!(manifest["tools"], json!([]));
    }

    fn harness_registration_for(name: &str, description: &str) -> KeiToolRegistration {
        let _ = description;
        KeiToolRegistration {
            service: "local".into(),
            source: "harness".into(),
            operation_class: "write".into(),
            route: ToolRoute {
                connector_binding: None,
                harness_executor: Some(HarnessExecutorRoute {
                    executor: "pi".into(),
                    registration: name.into(),
                }),
            },
            required_capabilities: None,
            resource_types: None,
            plan: None,
        }
    }

    #[test]
    fn export_rejects_connector_route_without_agent_id() {
        for agent_id in ["", "  "] {
            let mut registration = connector_registration();
            registration
                .route
                .connector_binding
                .as_mut()
                .unwrap()
                .agent_id = agent_id.into();
            let error = export_one(registration).unwrap_err();
            assert!(error.contains("agent_id"), "{error}");
        }
    }

    #[test]
    fn export_rejects_empty_service() {
        let mut registry = ToolRegistry::new();
        registry.register(
            plain("local.echo", "Echo"),
            Some(KeiToolRegistration {
                service: String::new(),
                source: "harness".into(),
                operation_class: "write".into(),
                route: ToolRoute {
                    connector_binding: None,
                    harness_executor: Some(HarnessExecutorRoute {
                        executor: "pi".into(),
                        registration: "local.echo".into(),
                    }),
                },
                ..Default::default()
            }),
        );
        assert!(registry.export_kei_tool_manifest().is_err());
    }

    #[test]
    fn export_excludes_ungoverned_tools() {
        let mut registry = ToolRegistry::new();
        registry.register(plain("local_echo", "Echo"), None);
        let manifest: Value =
            serde_json::from_slice(&registry.export_kei_tool_manifest().unwrap()).unwrap();
        assert_eq!(manifest["schema"], json!("kei.tool-manifest/v4"));
        assert_eq!(manifest["tools"], json!([]));
    }

    #[test]
    fn export_rejects_both_route_branches() {
        let mut registry = ToolRegistry::new();
        registry.register(
            plain("t", "T"),
            Some(KeiToolRegistration {
                service: "s".into(),
                source: "s".into(),
                operation_class: "read".into(),
                route: ToolRoute {
                    connector_binding: Some(ConnectorBindingRoute {
                        agent_id: "a".into(),
                        connector_id: "c".into(),
                    }),
                    harness_executor: Some(HarnessExecutorRoute {
                        executor: "e".into(),
                        registration: "r".into(),
                    }),
                },
                required_capabilities: Some(vec!["cap".into()]),
                ..Default::default()
            }),
        );
        let error = registry.export_kei_tool_manifest().unwrap_err();
        assert_eq!(error, "route must contain exactly one branch");
    }

    #[test]
    fn export_rejects_invalid_operation_class() {
        let error = export_one(KeiToolRegistration {
            operation_class: "admin".into(),
            ..harness_registration()
        })
        .unwrap_err();
        assert!(error.contains("operation_class"), "{error}");
    }

    #[test]
    fn export_rejects_empty_capability() {
        let error = export_one(KeiToolRegistration {
            required_capabilities: Some(vec!["issue.read".into(), "  ".into()]),
            ..connector_registration()
        })
        .unwrap_err();
        assert!(error.contains("required_capabilities"), "{error}");
    }

    #[test]
    fn register_replaces_stale_registration() {
        let mut registry = ToolRegistry::new();
        registry.register(plain("t", "T"), Some(connector_registration()));
        // Re-register without a registration: the stale one is deleted.
        registry.register(plain("t", "T"), None);
        let manifest: Value =
            serde_json::from_slice(&registry.export_kei_tool_manifest().unwrap()).unwrap();
        assert_eq!(manifest["tools"], json!([]));
    }
}
