//! Typed Kei tool-manifest/v3 and v4 definitions, serialization and loading.
//!
//! v4 is the default and the only format the sync helpers send. The v3 parser
//! and serializer remain for existing documents and are deprecated.
use serde_json::{Map, Value, json};
use std::path::Path;

pub const MANIFEST_SCHEMA_V3: &str = "kei.tool-manifest/v3";

/// Error codes for a rejected manifest, per the shared loader contract in
/// `fixtures/toolspec/manifest-v3/README.md`.
pub const CODE_INVALID_JSON: &str = "invalid_json";
pub const CODE_INVALID_TYPE: &str = "invalid_type";
pub const CODE_UNSUPPORTED_SCHEMA: &str = "unsupported_schema";
pub const CODE_UNKNOWN_FIELD: &str = "unknown_field";
pub const CODE_MISSING_FIELD: &str = "missing_field";
pub const CODE_INVALID_OPERATION_CLASS: &str = "invalid_operation_class";
pub const CODE_INVALID_ROUTE: &str = "invalid_route";
pub const CODE_DUPLICATE_TOOL_NAME: &str = "duplicate_tool_name";

#[derive(Debug, Clone, PartialEq)]
pub struct ToolSpec {
    pub name: String,
    pub description: String,
    pub parameters: Option<Map<String, Value>>,
    pub service: String,
    pub source: String,
    pub operation_class: String,
    pub route: Route,
    pub required_capabilities: Vec<String>,
    pub resource_types: Vec<ResourceType>,
    pub enabled: Option<bool>,
    /// Connector-only execution plan, carried verbatim in v4 manifests
    /// (`Option` distinguishes an absent `plan` from `{}`).
    pub plan: Option<Value>,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Route {
    HarnessExecutor(HarnessExecutor),
    ConnectorBinding(ConnectorBinding),
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HarnessExecutor {
    pub executor: String,
    pub registration: String,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConnectorBinding {
    pub agent_id: String,
    pub connector_id: String,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResourceType {
    pub r#type: String,
    pub parent_type: Option<String>,
}

impl ToolSpec {
    /// Runtime checks shared by the v3 and v4 wire serializers. v3 also needs
    /// a description; v4 allows an empty one.
    fn validate_for_wire(&self) -> Result<(), String> {
        for (field, value) in [
            ("name", &self.name),
            ("service", &self.service),
            ("source", &self.source),
        ] {
            if value.is_empty() {
                return Err(format!("invalid ToolSpec: {field} is required"));
            }
        }
        if self.operation_class != "read" && self.operation_class != "write" {
            return Err("invalid ToolSpec: operation_class must be read or write".into());
        }
        match &self.route {
            Route::HarnessExecutor(v) => {
                if v.executor.is_empty() || v.registration.is_empty() {
                    return Err(
                        "invalid ToolSpec: harness_executor executor and registration are required"
                            .into(),
                    );
                }
                if !self.required_capabilities.is_empty() || !self.resource_types.is_empty() {
                    return Err("invalid ToolSpec: harness_executor routes omit connector-only required_capabilities and resource_types".into());
                }
            }
            Route::ConnectorBinding(v) => {
                if v.agent_id.is_empty() || v.connector_id.is_empty() {
                    return Err("invalid ToolSpec: connector_binding agent_id and connector_id are required".into());
                }
                if self.required_capabilities.is_empty() {
                    return Err("invalid ToolSpec: connector_binding required_capabilities must not be empty".into());
                }
            }
        }
        Ok(())
    }

    /// The route as the manifest wire object (shared by v3 and v4).
    fn wire_route(&self) -> Result<Value, String> {
        match &self.route {
            Route::HarnessExecutor(v) => Ok(
                json!({"harness_executor":{"executor":v.executor,"registration":v.registration}}),
            ),
            Route::ConnectorBinding(v) => Ok(
                json!({"connector_binding":{"agent_id":v.agent_id,"connector_id":v.connector_id}}),
            ),
        }
    }

    /// Convert to the manifest v3 wire object. Model parameters are omitted.
    #[deprecated(note = "kei.tool-manifest/v3 is deprecated; use `to_wire_v4`")]
    pub fn to_wire(&self) -> Result<Value, String> {
        if self.description.is_empty() {
            return Err("invalid ToolSpec: description is required".into());
        }
        self.validate_for_wire()?;
        let route = self.wire_route()?;
        let mut out = json!({"name":self.name,"description":self.description,"service":self.service,"source":self.source,"operation_class":self.operation_class,"route":route,"enabled":self.enabled.unwrap_or(true)});
        let o = out.as_object_mut().expect("object");
        if let Route::ConnectorBinding(_) = self.route {
            o.insert(
                "required_capabilities".into(),
                json!(self.required_capabilities),
            );
            if !self.resource_types.is_empty() {
                o.insert(
                    "resource_types".into(),
                    json!(
                        self.resource_types
                            .iter()
                            .map(|r| {
                                let mut v = json!({"type":r.r#type});
                                if let Some(p) = &r.parent_type {
                                    v["parent_type"] = json!(p);
                                }
                                v
                            })
                            .collect::<Vec<_>>()
                    ),
                );
            }
        }
        Ok(out)
    }

    /// Convert to the manifest v4 wire object. Unlike v3, `plan` is carried
    /// verbatim and an absent `enabled` is omitted (the server default is
    /// enabled). Model parameters are omitted. The entry is checked by the
    /// rules `parse_manifest_v4` applies, so whatever is returned loads again.
    pub fn to_wire_v4(&self) -> Result<Value, String> {
        self.validate_for_wire()?;
        let route = self.wire_route()?;
        // Key order follows the shared fixture, fixtures/kei/tool-manifest.v4.json.
        let mut out = json!({"name":self.name,"service":self.service,"source":self.source,"operation_class":self.operation_class,"route":route});
        let o = out.as_object_mut().expect("object");
        if let Route::ConnectorBinding(_) = self.route {
            o.insert(
                "required_capabilities".into(),
                json!(self.required_capabilities),
            );
            if !self.resource_types.is_empty() {
                o.insert(
                    "resource_types".into(),
                    json!(
                        self.resource_types
                            .iter()
                            .map(|r| {
                                let mut v = json!({"type":r.r#type});
                                if let Some(p) = &r.parent_type {
                                    v["parent_type"] = json!(p);
                                }
                                v
                            })
                            .collect::<Vec<_>>()
                    ),
                );
            }
        }
        o.insert("description".into(), json!(self.description));
        if let Some(enabled) = self.enabled {
            o.insert("enabled".into(), json!(enabled));
        }
        if let Some(plan) = &self.plan {
            o.insert("plan".into(), plan.clone());
        }
        // The entry stands alone here, so drop its index from the path.
        decode_tool_v4(&out, 0).map_err(|error| {
            let path = error.path().unwrap_or_default();
            format!(
                "invalid ToolSpec: {} at {}",
                error.code().unwrap_or_default(),
                path.strip_prefix("/tools/0").unwrap_or(path)
            )
        })?;
        Ok(out)
    }
}
/// Convert one spec to the v3 wire format.
#[deprecated(note = "kei.tool-manifest/v3 is deprecated; use `ToolSpec::to_wire_v4`")]
#[allow(deprecated)]
pub fn marshal_tool_v3(spec: &ToolSpec) -> Result<Vec<u8>, String> {
    serde_json::to_vec(&spec.to_wire()?).map_err(|e| e.to_string())
}
/// Serialize specs as a kei.tool-manifest/v3 document.
#[deprecated(note = "kei.tool-manifest/v3 is deprecated; use `marshal_manifest_v4`")]
#[allow(deprecated)]
pub fn marshal_manifest_v3(specs: &[ToolSpec]) -> Result<Vec<u8>, String> {
    let mut tools = Vec::with_capacity(specs.len());
    for (i, spec) in specs.iter().enumerate() {
        tools.push(
            spec.to_wire()
                .map_err(|e| format!("tool {i} ({:?}): {e}", spec.name))?,
        );
    }
    serde_json::to_vec(&json!({"schema":MANIFEST_SCHEMA_V3,"tools":tools}))
        .map_err(|e| e.to_string())
}

/// Serialize specs as a kei.tool-manifest/v4 document with an explicit
/// `sync_mode` (`replace` or `merge`; anything else is a local error before
/// any request). The marshalled document is validated with
/// `parse_manifest_v4` — one validator, so an invalid ToolSpec fails here
/// rather than at the server.
pub fn marshal_manifest_v4(specs: &[ToolSpec], sync_mode: &str) -> Result<Vec<u8>, String> {
    if !is_sync_mode(sync_mode) {
        return Err(SYNC_MODE_RULE.into());
    }
    let mut tools = Vec::with_capacity(specs.len());
    for (i, spec) in specs.iter().enumerate() {
        tools.push(
            spec.to_wire_v4()
                .map_err(|e| format!("tool {i} ({:?}): {e}", spec.name))?,
        );
    }
    let document = json!({"schema":MANIFEST_SCHEMA_V4,"sync_mode":sync_mode,"tools":tools});
    let data = serde_json::to_vec(&document).map_err(|e| e.to_string())?;
    parse_manifest_v4(&data).map_err(|e| e.to_string())?;
    Ok(data)
}

/// A rejected tool manifest document. `code()` is one of the `CODE_*`
/// contract codes; `path()` is a JSON pointer to the offending field and is
/// diagnostic only. The message never echoes field values.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ManifestRejection {
    code: &'static str,
    path: String,
}

impl ManifestRejection {
    /// The contract error code, one of the `CODE_*` constants.
    pub fn code(&self) -> &'static str {
        self.code
    }

    /// JSON pointer to the offending field; diagnostic only.
    pub fn path(&self) -> &str {
        &self.path
    }
}

impl std::fmt::Display for ManifestRejection {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.path.is_empty() {
            write!(f, "tool manifest: {}", self.code)
        } else {
            write!(f, "tool manifest: {} at {}", self.code, self.path)
        }
    }
}

/// A manifest loading failure: a rejected document carrying the contract code,
/// or an I/O failure reading the file in `load_manifest_v3` or
/// `load_manifest_v4` (the ordinary I/O error, not a manifest rejection).
#[derive(Debug)]
pub enum ManifestError {
    /// The document violates the loader contract.
    Invalid(ManifestRejection),
    /// Reading the manifest file failed.
    Io(std::io::Error),
}

impl ManifestError {
    /// The contract error code; `None` when reading the file failed.
    pub fn code(&self) -> Option<&'static str> {
        match self {
            Self::Invalid(rejection) => Some(rejection.code()),
            Self::Io(_) => None,
        }
    }

    /// JSON pointer to the offending field; diagnostic only, `None` when
    /// reading the file failed.
    pub fn path(&self) -> Option<&str> {
        match self {
            Self::Invalid(rejection) => Some(rejection.path()),
            Self::Io(_) => None,
        }
    }
}

impl std::fmt::Display for ManifestError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(rejection) => std::fmt::Display::fmt(rejection, f),
            Self::Io(error) => write!(f, "read tool manifest: {error}"),
        }
    }
}

impl std::error::Error for ManifestError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Invalid(_) => None,
            Self::Io(error) => Some(error),
        }
    }
}

fn manifest_error(code: &'static str, path: impl Into<String>) -> ManifestError {
    ManifestError::Invalid(ManifestRejection {
        code,
        path: path.into(),
    })
}

/// Load and validate a kei.tool-manifest/v3 file, returning the tools in file
/// order. An error reading the file is the ordinary I/O error, not a manifest
/// rejection.
#[deprecated(note = "kei.tool-manifest/v3 is deprecated; use `load_manifest_v4`")]
#[allow(deprecated)]
pub fn load_manifest_v3(path: impl AsRef<Path>) -> Result<Vec<ToolSpec>, ManifestError> {
    let data = std::fs::read(path.as_ref()).map_err(ManifestError::Io)?;
    parse_manifest_v3(&data)
}

/// Parse and validate a kei.tool-manifest/v3 document, returning the tools in
/// file order. A rejected document is a `ManifestError::Invalid` carrying the
/// contract code.
#[deprecated(note = "kei.tool-manifest/v3 is deprecated; use `parse_manifest_v4`")]
pub fn parse_manifest_v3(data: &[u8]) -> Result<Vec<ToolSpec>, ManifestError> {
    let doc: Value =
        serde_json::from_slice(data).map_err(|_| manifest_error(CODE_INVALID_JSON, ""))?;
    parse_document(doc)
}

fn parse_document(doc: Value) -> Result<Vec<ToolSpec>, ManifestError> {
    let obj = doc
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, ""))?;
    match obj.get("schema") {
        Some(Value::String(schema)) if schema == MANIFEST_SCHEMA_V3 => {}
        _ => return Err(manifest_error(CODE_UNSUPPORTED_SCHEMA, "/schema")),
    }
    let tools_list = match obj.get("tools") {
        None => return Err(manifest_error(CODE_MISSING_FIELD, "/tools")),
        Some(raw) => raw
            .as_array()
            .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, "/tools"))?,
    };
    for key in obj.keys() {
        if key != "schema" && key != "tools" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                format!("/{}", escape_pointer(key)),
            ));
        }
    }
    // Strict decode of the whole document first: objects, known fields only,
    // correct JSON types.
    let mut decoded = Vec::with_capacity(tools_list.len());
    for (i, raw) in tools_list.iter().enumerate() {
        decoded.push(decode_tool(raw, i)?);
    }
    // Then validate each tool in file order, and check names against earlier
    // tools.
    let mut specs = Vec::with_capacity(decoded.len());
    let mut seen = std::collections::HashSet::with_capacity(decoded.len());
    for (i, tool) in decoded.into_iter().enumerate() {
        let spec = validate_tool(tool, i)?;
        if !seen.insert(spec.name.clone()) {
            return Err(manifest_error(
                CODE_DUPLICATE_TOOL_NAME,
                tool_pointer(i, &["name"]),
            ));
        }
        specs.push(spec);
    }
    Ok(specs)
}

/// The tool fields the contract allows, all others are `unknown_field`.
const TOOL_FIELDS: [&str; 10] = [
    "name",
    "description",
    "service",
    "source",
    "operation_class",
    "route",
    "required_capabilities",
    "resource_types",
    "parameters",
    "enabled",
];

/// One strictly decoded manifest tool; `None` distinguishes an absent field
/// from an empty value.
#[derive(Default)]
struct WireTool {
    name: Option<String>,
    description: Option<String>,
    service: Option<String>,
    source: Option<String>,
    operation_class: Option<String>,
    route: Option<WireRoute>,
    required_capabilities: Option<Vec<String>>,
    resource_types: Option<Vec<WireResourceType>>,
    parameters: Option<Map<String, Value>>,
    enabled: Option<bool>,
}

#[derive(Default)]
struct WireRoute {
    harness_executor: Option<WireHarnessExecutor>,
    connector_binding: Option<WireConnectorBinding>,
}

#[derive(Default)]
struct WireHarnessExecutor {
    executor: Option<String>,
    registration: Option<String>,
}

#[derive(Default)]
struct WireConnectorBinding {
    agent_id: Option<String>,
    connector_id: Option<String>,
}

#[derive(Default)]
struct WireResourceType {
    r#type: Option<String>,
    parent_type: Option<String>,
}

fn decode_tool(raw: &Value, index: usize) -> Result<WireTool, ManifestError> {
    let obj = raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &[])))?;
    for key in obj.keys() {
        if !TOOL_FIELDS.contains(&key.as_str()) {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                tool_pointer(index, &[key.as_str()]),
            ));
        }
    }
    let mut tool = WireTool::default();
    if let Some(v) = obj.get("name") {
        tool.name = Some(json_string(v, &tool_pointer(index, &["name"]))?);
    }
    if let Some(v) = obj.get("description") {
        tool.description = Some(json_string(v, &tool_pointer(index, &["description"]))?);
    }
    if let Some(v) = obj.get("service") {
        tool.service = Some(json_string(v, &tool_pointer(index, &["service"]))?);
    }
    if let Some(v) = obj.get("source") {
        tool.source = Some(json_string(v, &tool_pointer(index, &["source"]))?);
    }
    if let Some(v) = obj.get("operation_class") {
        tool.operation_class = Some(json_string(v, &tool_pointer(index, &["operation_class"]))?);
    }
    if let Some(v) = obj.get("route") {
        tool.route = Some(decode_route(v, index)?);
    }
    if let Some(v) = obj.get("required_capabilities") {
        tool.required_capabilities = Some(json_string_array(
            v,
            &tool_pointer(index, &["required_capabilities"]),
        )?);
    }
    if let Some(v) = obj.get("resource_types") {
        let elements = v.as_array().ok_or_else(|| {
            manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["resource_types"]))
        })?;
        let mut rts = Vec::with_capacity(elements.len());
        for (j, element) in elements.iter().enumerate() {
            rts.push(decode_resource_type(element, index, j)?);
        }
        tool.resource_types = Some(rts);
    }
    if let Some(v) = obj.get("parameters") {
        tool.parameters = Some(
            v.as_object()
                .ok_or_else(|| {
                    manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["parameters"]))
                })?
                .clone(),
        );
    }
    if let Some(v) = obj.get("enabled") {
        tool.enabled =
            Some(v.as_bool().ok_or_else(|| {
                manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["enabled"]))
            })?);
    }
    Ok(tool)
}

fn decode_route(raw: &Value, index: usize) -> Result<WireRoute, ManifestError> {
    let obj = raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["route"])))?;
    for key in obj.keys() {
        if key != "harness_executor" && key != "connector_binding" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                tool_pointer(index, &["route", key.as_str()]),
            ));
        }
    }
    let mut route = WireRoute::default();
    if let Some(v) = obj.get("harness_executor") {
        let he = v.as_object().ok_or_else(|| {
            manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["route", "harness_executor"]),
            )
        })?;
        for key in he.keys() {
            if key != "executor" && key != "registration" {
                return Err(manifest_error(
                    CODE_UNKNOWN_FIELD,
                    tool_pointer(index, &["route", "harness_executor", key.as_str()]),
                ));
            }
        }
        let mut executor = None;
        let mut registration = None;
        if let Some(v) = he.get("executor") {
            executor = Some(json_string(
                v,
                &tool_pointer(index, &["route", "harness_executor", "executor"]),
            )?);
        }
        if let Some(v) = he.get("registration") {
            registration = Some(json_string(
                v,
                &tool_pointer(index, &["route", "harness_executor", "registration"]),
            )?);
        }
        route.harness_executor = Some(WireHarnessExecutor {
            executor,
            registration,
        });
    }
    if let Some(v) = obj.get("connector_binding") {
        let cb = v.as_object().ok_or_else(|| {
            manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["route", "connector_binding"]),
            )
        })?;
        for key in cb.keys() {
            if key != "agent_id" && key != "connector_id" {
                return Err(manifest_error(
                    CODE_UNKNOWN_FIELD,
                    tool_pointer(index, &["route", "connector_binding", key.as_str()]),
                ));
            }
        }
        let mut agent_id = None;
        let mut connector_id = None;
        if let Some(v) = cb.get("agent_id") {
            agent_id = Some(json_string(
                v,
                &tool_pointer(index, &["route", "connector_binding", "agent_id"]),
            )?);
        }
        if let Some(v) = cb.get("connector_id") {
            connector_id = Some(json_string(
                v,
                &tool_pointer(index, &["route", "connector_binding", "connector_id"]),
            )?);
        }
        route.connector_binding = Some(WireConnectorBinding {
            agent_id,
            connector_id,
        });
    }
    Ok(route)
}

fn decode_resource_type(
    raw: &Value,
    index: usize,
    j: usize,
) -> Result<WireResourceType, ManifestError> {
    let base = format!("/tools/{index}/resource_types/{j}");
    let obj = raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, &base))?;
    for key in obj.keys() {
        if key != "type" && key != "parent_type" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                format!("{base}/{}", escape_pointer(key)),
            ));
        }
    }
    let r#type = match obj.get("type") {
        Some(v) => Some(json_string(v, &format!("{base}/type"))?),
        None => None,
    };
    let parent_type = match obj.get("parent_type") {
        Some(v) => Some(json_string(v, &format!("{base}/parent_type"))?),
        None => None,
    };
    Ok(WireResourceType {
        r#type,
        parent_type,
    })
}

/// Runs the per-tool semantic checks in contract order: name, description,
/// service, source, operation_class, route, then the route rules and resource
/// types. The duplicate-name check runs after, in `parse_document`.
fn validate_tool(tool: WireTool, index: usize) -> Result<ToolSpec, ManifestError> {
    let name = required_string(tool.name, &tool_pointer(index, &["name"]))?;
    let description = required_string(tool.description, &tool_pointer(index, &["description"]))?;
    let service = required_string(tool.service, &tool_pointer(index, &["service"]))?;
    let source = required_string(tool.source, &tool_pointer(index, &["source"]))?;
    let operation_class = match tool.operation_class.as_deref() {
        None | Some("") => {
            return Err(manifest_error(
                CODE_MISSING_FIELD,
                tool_pointer(index, &["operation_class"]),
            ));
        }
        Some("read") | Some("write") => tool.operation_class.expect("checked"),
        Some(_) => {
            return Err(manifest_error(
                CODE_INVALID_OPERATION_CLASS,
                tool_pointer(index, &["operation_class"]),
            ));
        }
    };
    let wire_route = tool
        .route
        .ok_or_else(|| manifest_error(CODE_MISSING_FIELD, tool_pointer(index, &["route"])))?;
    let mut kinds = 0;
    let mut route = None;
    if let Some(he) = wire_route.harness_executor {
        kinds += 1;
        if he.executor.as_deref().is_none_or(str::is_empty)
            || he.registration.as_deref().is_none_or(str::is_empty)
        {
            return Err(manifest_error(
                CODE_INVALID_ROUTE,
                tool_pointer(index, &["route", "harness_executor"]),
            ));
        }
        route = Some(Route::HarnessExecutor(HarnessExecutor {
            executor: he.executor.expect("checked"),
            registration: he.registration.expect("checked"),
        }));
    }
    if let Some(cb) = wire_route.connector_binding {
        kinds += 1;
        if cb.agent_id.as_deref().is_none_or(str::is_empty)
            || cb.connector_id.as_deref().is_none_or(str::is_empty)
        {
            return Err(manifest_error(
                CODE_INVALID_ROUTE,
                tool_pointer(index, &["route", "connector_binding"]),
            ));
        }
        route = Some(Route::ConnectorBinding(ConnectorBinding {
            agent_id: cb.agent_id.expect("checked"),
            connector_id: cb.connector_id.expect("checked"),
        }));
    }
    if kinds != 1 {
        return Err(manifest_error(
            CODE_INVALID_ROUTE,
            tool_pointer(index, &["route"]),
        ));
    }
    let route = route.expect("exactly one kind");
    // Route rules, in contract order: a harness tool carries neither
    // connector-only field, not even empty; a connector tool needs a
    // non-empty required_capabilities and, when present, non-empty
    // resource_types.
    let required_capabilities = match &route {
        Route::HarnessExecutor(_) => {
            if tool.required_capabilities.is_some() {
                return Err(manifest_error(
                    CODE_INVALID_ROUTE,
                    tool_pointer(index, &["required_capabilities"]),
                ));
            }
            if tool.resource_types.is_some() {
                return Err(manifest_error(
                    CODE_INVALID_ROUTE,
                    tool_pointer(index, &["resource_types"]),
                ));
            }
            Vec::new()
        }
        Route::ConnectorBinding(_) => {
            let capabilities = match &tool.required_capabilities {
                Some(caps) if !caps.is_empty() => caps.clone(),
                _ => {
                    return Err(manifest_error(
                        CODE_INVALID_ROUTE,
                        tool_pointer(index, &["required_capabilities"]),
                    ));
                }
            };
            if tool.resource_types.as_ref().is_some_and(Vec::is_empty) {
                return Err(manifest_error(
                    CODE_INVALID_ROUTE,
                    tool_pointer(index, &["resource_types"]),
                ));
            }
            capabilities
        }
    };
    let mut resource_types = Vec::new();
    if let Some(rts) = &tool.resource_types {
        for (j, rt) in rts.iter().enumerate() {
            let type_name = match &rt.r#type {
                Some(name) if !name.is_empty() => name.clone(),
                _ => {
                    return Err(manifest_error(
                        CODE_MISSING_FIELD,
                        format!("/tools/{index}/resource_types/{j}/type"),
                    ));
                }
            };
            resource_types.push(ResourceType {
                r#type: type_name,
                parent_type: rt.parent_type.clone(),
            });
        }
    }
    Ok(ToolSpec {
        name,
        description,
        parameters: tool.parameters,
        service,
        source,
        operation_class,
        route,
        required_capabilities,
        resource_types,
        enabled: tool.enabled,
        plan: None,
    })
}

fn json_string(value: &Value, path: &str) -> Result<String, ManifestError> {
    value
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, path))
}

fn json_string_array(value: &Value, path: &str) -> Result<Vec<String>, ManifestError> {
    let elements = value
        .as_array()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, path))?;
    let mut out = Vec::with_capacity(elements.len());
    for (i, element) in elements.iter().enumerate() {
        out.push(json_string(element, &format!("{path}/{i}"))?);
    }
    Ok(out)
}

/// A required string must be present and non-empty; both are `missing_field`.
fn required_string(value: Option<String>, path: &str) -> Result<String, ManifestError> {
    match value {
        Some(s) if !s.is_empty() => Ok(s),
        _ => Err(manifest_error(CODE_MISSING_FIELD, path)),
    }
}

/// A non-empty string member (v4 `str()` semantics): present, a string, and
/// not blank after trimming.
fn non_empty_string(value: Option<&Value>, path: &str) -> Result<String, ManifestError> {
    match value {
        Some(Value::String(s)) if !s.trim().is_empty() => Ok(s.clone()),
        Some(_) => Err(manifest_error(CODE_INVALID_TYPE, path)),
        None => Err(manifest_error(CODE_MISSING_FIELD, path)),
    }
}

fn tool_pointer(index: usize, fields: &[&str]) -> String {
    let mut pointer = format!("/tools/{index}");
    for field in fields {
        pointer.push('/');
        pointer.push_str(&escape_pointer(field));
    }
    pointer
}

/// Escapes a JSON pointer token (RFC 6901).
fn escape_pointer(s: &str) -> String {
    s.replace('~', "~0").replace('/', "~1")
}

// --- kei.tool-manifest/v4 -------------------------------------------------

pub const MANIFEST_SCHEMA_V4: &str = "kei.tool-manifest/v4";

/// The two v4 sync modes; anything else is rejected locally before any
/// request is sent.
pub const SYNC_MODE_REPLACE: &str = "replace";
pub const SYNC_MODE_MERGE: &str = "merge";
pub(crate) const SYNC_MODE_RULE: &str = "sync_mode must be replace or merge";

pub(crate) fn is_sync_mode(mode: &str) -> bool {
    mode == SYNC_MODE_REPLACE || mode == SYNC_MODE_MERGE
}

/// Additional error codes for a rejected v4 manifest, per the loader contract
/// in `fixtures/toolspec/manifest-v4/README.md`.
pub const CODE_INVALID_SYNC_MODE: &str = "invalid_sync_mode";
pub const CODE_INVALID_PLAN: &str = "invalid_plan";
pub const CODE_TOO_MANY_TOOLS: &str = "too_many_tools";

/// The v4 tool fields; like v3 but `parameters` is replaced by `plan`.
const TOOL_FIELDS_V4: [&str; 10] = [
    "name",
    "description",
    "service",
    "source",
    "operation_class",
    "route",
    "required_capabilities",
    "resource_types",
    "plan",
    "enabled",
];

const PLAN_FIELDS: [&str; 3] = ["args_schema", "context_schema", "operations"];
const OPERATION_FIELDS: [&str; 5] = [
    "id",
    "capability",
    "resource",
    "provider_resource_template",
    "provider_input",
];
const REFERENCE_FIELDS: [&str; 4] = ["from", "pointer", "field", "type"];

const MAX_TOOLS: usize = 256;
const MAX_NAME_LEN: usize = 128;
const MAX_SOURCE_LEN: usize = 64;
const MAX_SERVICE_LEN: usize = 64;
const MAX_DESCRIPTION_LEN: usize = 1024;
const MAX_SCHEMA_PROPERTIES: usize = 64;
const MAX_SCHEMA_ITEMS: u64 = 256;
const MAX_OPERATIONS: usize = 32;
const MAX_SCHEMA_DEPTH: usize = 16;
const MAX_BOUND_NODES: usize = 256;
const MAX_BOUND_DEPTH: usize = 16;

/// Load and validate a kei.tool-manifest/v4 file, returning the tools in file
/// order. An error reading the file is the ordinary I/O error, not a manifest
/// rejection.
pub fn load_manifest_v4(path: impl AsRef<Path>) -> Result<Vec<ToolSpec>, ManifestError> {
    let data = std::fs::read(path.as_ref()).map_err(ManifestError::Io)?;
    parse_manifest_v4(&data)
}

/// Parse and validate a kei.tool-manifest/v4 document, returning the tools in
/// file order. A rejected document is a `ManifestError::Invalid` carrying the
/// contract code. Mirrors the v4 loader contract and the server's strict
/// decoder: unknown fields, unclosed plan schemas and plan/resource
/// inconsistencies are rejected.
pub fn parse_manifest_v4(data: &[u8]) -> Result<Vec<ToolSpec>, ManifestError> {
    let doc: Value =
        serde_json::from_slice(data).map_err(|_| manifest_error(CODE_INVALID_JSON, ""))?;
    let tools_list = document_tools_v4(&doc)?;
    let mut specs = Vec::with_capacity(tools_list.len());
    let mut seen = std::collections::HashSet::with_capacity(tools_list.len());
    for (i, raw) in tools_list.iter().enumerate() {
        let spec = decode_tool_v4(raw, i)?;
        if !seen.insert(spec.name.clone()) {
            return Err(manifest_error(
                CODE_DUPLICATE_TOOL_NAME,
                tool_pointer(i, &["name"]),
            ));
        }
        specs.push(spec);
    }
    Ok(specs)
}

/// Check everything in a v4 document except its tool entries, and return
/// those. Shared with the linter.
pub(crate) fn document_tools_v4(doc: &Value) -> Result<&Vec<Value>, ManifestError> {
    let obj = doc
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, ""))?;
    for key in obj.keys() {
        if key != "schema" && key != "sync_mode" && key != "tools" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                format!("/{}", escape_pointer(key)),
            ));
        }
    }
    match obj.get("schema") {
        Some(Value::String(schema)) if schema == MANIFEST_SCHEMA_V4 => {}
        _ => return Err(manifest_error(CODE_UNSUPPORTED_SCHEMA, "/schema")),
    }
    if let Some(mode) = obj.get("sync_mode") {
        if !mode.as_str().is_some_and(is_sync_mode) {
            return Err(manifest_error(CODE_INVALID_SYNC_MODE, "/sync_mode"));
        }
    }
    let tools_list = match obj.get("tools") {
        None => return Err(manifest_error(CODE_MISSING_FIELD, "/tools")),
        Some(raw) => raw
            .as_array()
            .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, "/tools"))?,
    };
    if tools_list.len() > MAX_TOOLS {
        return Err(manifest_error(CODE_TOO_MANY_TOOLS, "/tools"));
    }
    Ok(tools_list)
}

/// Decode and validate one v4 tool entry, in one pass. Shared with the linter.
pub(crate) fn decode_tool_v4(raw: &Value, index: usize) -> Result<ToolSpec, ManifestError> {
    let obj = raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &[])))?;
    for key in obj.keys() {
        if !TOOL_FIELDS_V4.contains(&key.as_str()) {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                tool_pointer(index, &[key.as_str()]),
            ));
        }
    }
    let name = non_empty_string(obj.get("name"), &tool_pointer(index, &["name"]))?;
    if !valid_v4_name(&name) {
        return Err(manifest_error(
            CODE_INVALID_TYPE,
            tool_pointer(index, &["name"]),
        ));
    }
    let description = match obj.get("description") {
        Some(Value::String(s)) if s.chars().count() <= MAX_DESCRIPTION_LEN => s.clone(),
        Some(_) => {
            return Err(manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["description"]),
            ));
        }
        None => {
            return Err(manifest_error(
                CODE_MISSING_FIELD,
                tool_pointer(index, &["description"]),
            ));
        }
    };
    let service = non_empty_string(obj.get("service"), &tool_pointer(index, &["service"]))?;
    if service.len() > MAX_SERVICE_LEN || service.chars().any(char::is_whitespace) {
        return Err(manifest_error(
            CODE_INVALID_TYPE,
            tool_pointer(index, &["service"]),
        ));
    }
    let source = non_empty_string(obj.get("source"), &tool_pointer(index, &["source"]))?;
    if !valid_v4_source(&source) {
        return Err(manifest_error(
            CODE_INVALID_TYPE,
            tool_pointer(index, &["source"]),
        ));
    }
    let operation_class = match obj.get("operation_class").and_then(Value::as_str) {
        Some("read") | Some("write") => obj
            .get("operation_class")
            .and_then(Value::as_str)
            .expect("checked")
            .to_owned(),
        Some(_) => {
            return Err(manifest_error(
                CODE_INVALID_OPERATION_CLASS,
                tool_pointer(index, &["operation_class"]),
            ));
        }
        None => {
            return Err(manifest_error(
                CODE_MISSING_FIELD,
                tool_pointer(index, &["operation_class"]),
            ));
        }
    };
    let enabled =
        match obj.get("enabled") {
            None => None,
            Some(v) => Some(v.as_bool().ok_or_else(|| {
                manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["enabled"]))
            })?),
        };

    // Route: an object with exactly one branch.
    let route_raw = obj
        .get("route")
        .ok_or_else(|| manifest_error(CODE_MISSING_FIELD, tool_pointer(index, &["route"])))?;
    let route_obj = route_raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, tool_pointer(index, &["route"])))?;
    for key in route_obj.keys() {
        if key != "harness_executor" && key != "connector_binding" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                tool_pointer(index, &["route", key.as_str()]),
            ));
        }
    }
    if route_obj.len() != 1 {
        return Err(manifest_error(
            CODE_INVALID_ROUTE,
            tool_pointer(index, &["route"]),
        ));
    }

    // Strictly decode the connector-only fields up front so validation below
    // works on typed values; the harness branch rejects their presence.
    let required_capabilities = match obj.get("required_capabilities") {
        Some(Value::Array(list)) => {
            let mut caps = Vec::with_capacity(list.len());
            for (j, element) in list.iter().enumerate() {
                let Some(s) = element.as_str() else {
                    return Err(manifest_error(
                        CODE_INVALID_TYPE,
                        format!("{}/{j}", tool_pointer(index, &["required_capabilities"])),
                    ));
                };
                caps.push(s.to_owned());
            }
            caps
        }
        Some(_) => {
            return Err(manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["required_capabilities"]),
            ));
        }
        None => Vec::new(),
    };
    let resource_types = match obj.get("resource_types") {
        Some(Value::Array(list)) => {
            let mut rts = Vec::with_capacity(list.len());
            for (j, entry) in list.iter().enumerate() {
                rts.push(decode_resource_type_v4(entry, index, j)?);
            }
            rts
        }
        Some(_) => {
            return Err(manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["resource_types"]),
            ));
        }
        None => Vec::new(),
    };
    let plan = match obj.get("plan") {
        Some(v) => Some(Value::Object(
            v.as_object()
                .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, tool_pointer(index, &["plan"])))?
                .clone(),
        )),
        None => None,
    };

    let route = if let Some(he_raw) = route_obj.get("harness_executor") {
        let he = he_raw.as_object().ok_or_else(|| {
            manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["route", "harness_executor"]),
            )
        })?;
        for key in he.keys() {
            if key != "executor" && key != "registration" {
                return Err(manifest_error(
                    CODE_UNKNOWN_FIELD,
                    tool_pointer(index, &["route", "harness_executor", key.as_str()]),
                ));
            }
        }
        let executor = non_empty_string(
            he.get("executor"),
            &tool_pointer(index, &["route", "harness_executor", "executor"]),
        )?;
        let registration = non_empty_string(
            he.get("registration"),
            &tool_pointer(index, &["route", "harness_executor", "registration"]),
        )?;
        if obj.contains_key("plan") {
            return Err(manifest_error(
                CODE_INVALID_ROUTE,
                tool_pointer(index, &["plan"]),
            ));
        }
        if obj.contains_key("required_capabilities") {
            return Err(manifest_error(
                CODE_INVALID_ROUTE,
                tool_pointer(index, &["required_capabilities"]),
            ));
        }
        if obj.contains_key("resource_types") {
            return Err(manifest_error(
                CODE_INVALID_ROUTE,
                tool_pointer(index, &["resource_types"]),
            ));
        }
        Route::HarnessExecutor(HarnessExecutor {
            executor,
            registration,
        })
    } else {
        let cb_raw = route_obj
            .get("connector_binding")
            .expect("exactly one branch");
        let cb = cb_raw.as_object().ok_or_else(|| {
            manifest_error(
                CODE_INVALID_TYPE,
                tool_pointer(index, &["route", "connector_binding"]),
            )
        })?;
        for key in cb.keys() {
            if key != "agent_id" && key != "connector_id" {
                return Err(manifest_error(
                    CODE_UNKNOWN_FIELD,
                    tool_pointer(index, &["route", "connector_binding", key.as_str()]),
                ));
            }
        }
        let agent_id = non_empty_string(
            cb.get("agent_id"),
            &tool_pointer(index, &["route", "connector_binding", "agent_id"]),
        )?;
        let connector_id = non_empty_string(
            cb.get("connector_id"),
            &tool_pointer(index, &["route", "connector_binding", "connector_id"]),
        )?;
        validate_plan_v4(
            plan.as_ref(),
            &required_capabilities,
            &resource_types,
            index,
        )?;
        Route::ConnectorBinding(ConnectorBinding {
            agent_id,
            connector_id,
        })
    };

    Ok(ToolSpec {
        name,
        description,
        parameters: None,
        service,
        source,
        operation_class,
        route,
        required_capabilities,
        resource_types,
        enabled,
        plan,
    })
}

fn decode_resource_type_v4(
    raw: &Value,
    index: usize,
    j: usize,
) -> Result<ResourceType, ManifestError> {
    let base = format!("/tools/{index}/resource_types/{j}");
    let obj = raw
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, &base))?;
    for key in obj.keys() {
        if key != "type" && key != "parent_type" {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                format!("{base}/{}", escape_pointer(key)),
            ));
        }
    }
    let r#type = non_empty_string(obj.get("type"), &format!("{base}/type"))?;
    let parent_type = match obj.get("parent_type") {
        None => None,
        Some(v) => Some(non_empty_string(Some(v), &format!("{base}/parent_type"))?),
    };
    Ok(ResourceType {
        r#type,
        parent_type,
    })
}

/// Validate a connector tool's execution plan against its declared
/// capabilities and resource types.
fn validate_plan_v4(
    plan: Option<&Value>,
    caps: &[String],
    resources: &[ResourceType],
    index: usize,
) -> Result<(), ManifestError> {
    // required_capabilities: non-empty, non-empty entries, no duplicates.
    let caps_path = tool_pointer(index, &["required_capabilities"]);
    if caps.is_empty() {
        return Err(manifest_error(CODE_INVALID_ROUTE, &caps_path));
    }
    for (j, capability) in caps.iter().enumerate() {
        if capability.trim().is_empty() || caps[..j].contains(capability) {
            return Err(manifest_error(
                CODE_INVALID_PLAN,
                format!("{caps_path}/{j}"),
            ));
        }
    }

    let plan =
        plan.ok_or_else(|| manifest_error(CODE_INVALID_PLAN, tool_pointer(index, &["plan"])))?;
    let plan = plan
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, tool_pointer(index, &["plan"])))?;
    for key in plan.keys() {
        if !PLAN_FIELDS.contains(&key.as_str()) {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                tool_pointer(index, &["plan", key.as_str()]),
            ));
        }
    }
    let args = plan.get("args_schema").ok_or_else(|| {
        manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "args_schema"]),
        )
    })?;
    let args_path = tool_pointer(index, &["plan", "args_schema"]);
    validate_schema_node_v4(args, &args_path, 0)?;
    let context = plan.get("context_schema").ok_or_else(|| {
        manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "context_schema"]),
        )
    })?;
    let context_path = tool_pointer(index, &["plan", "context_schema"]);
    validate_schema_node_v4(context, &context_path, 0)?;
    if args.get("type").and_then(Value::as_str) != Some("object")
        || context.get("type").and_then(Value::as_str) != Some("object")
    {
        return Err(manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan"]),
        ));
    }
    let args = args.as_object().expect("object schema");
    let context = context.as_object().expect("object schema");

    let operations = plan.get("operations").ok_or_else(|| {
        manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "operations"]),
        )
    })?;
    let operations = operations.as_array().ok_or_else(|| {
        manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "operations"]),
        )
    })?;
    if operations.is_empty() || operations.len() > MAX_OPERATIONS {
        return Err(manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "operations"]),
        ));
    }

    let mut ids = std::collections::HashSet::with_capacity(operations.len());
    let mut used = std::collections::HashSet::with_capacity(caps.len());
    let mut has_resource = false;
    for (j, op_raw) in operations.iter().enumerate() {
        let op = op_raw.as_object().ok_or_else(|| {
            manifest_error(
                CODE_INVALID_PLAN,
                tool_pointer(index, &["plan", "operations", &j.to_string()]),
            )
        })?;
        for key in op.keys() {
            if !OPERATION_FIELDS.contains(&key.as_str()) {
                return Err(manifest_error(
                    CODE_UNKNOWN_FIELD,
                    tool_pointer(index, &["plan", "operations", &j.to_string(), key.as_str()]),
                ));
            }
        }
        let op_base = tool_pointer(index, &["plan", "operations", &j.to_string()]);
        let id = non_empty_string(op.get("id"), &format!("{op_base}/id"))?;
        let capability = non_empty_string(op.get("capability"), &format!("{op_base}/capability"))?;
        let template = non_empty_string(
            op.get("provider_resource_template"),
            &format!("{op_base}/provider_resource_template"),
        )?;
        if !ids.insert(id) || !caps.contains(&capability) {
            return Err(manifest_error(CODE_INVALID_PLAN, &op_base));
        }
        used.insert(capability);
        let input = op.get("provider_input").ok_or_else(|| {
            manifest_error(CODE_INVALID_PLAN, format!("{op_base}/provider_input"))
        })?;
        let mut nodes = 0usize;
        bounded_value_v4(input, 0, &mut nodes, &format!("{op_base}/provider_input"))?;
        match op.get("resource") {
            None => {
                // A resource-less operation needs a literal template.
                if template.contains('{') || template.contains('}') {
                    return Err(manifest_error(
                        CODE_INVALID_PLAN,
                        format!("{op_base}/provider_resource_template"),
                    ));
                }
            }
            Some(res) => {
                has_resource = true;
                let res = res.as_object().ok_or_else(|| {
                    manifest_error(CODE_INVALID_PLAN, format!("{op_base}/resource"))
                })?;
                for key in res.keys() {
                    if key != "type" && key != "id" && key != "parent" {
                        return Err(manifest_error(
                            CODE_UNKNOWN_FIELD,
                            format!("{op_base}/resource/{}", escape_pointer(key)),
                        ));
                    }
                }
                let r#type =
                    non_empty_string(res.get("type"), &format!("{op_base}/resource/type"))?;
                if let Some(id_ref) = res.get("id") {
                    validate_reference_v4(
                        id_ref,
                        args,
                        context,
                        &format!("{op_base}/resource/id"),
                    )?;
                }
                let mut parent_type = None;
                if let Some(parent) = res.get("parent") {
                    let parent = parent.as_object().ok_or_else(|| {
                        manifest_error(CODE_INVALID_PLAN, format!("{op_base}/resource/parent"))
                    })?;
                    for key in parent.keys() {
                        if key != "type" && key != "id" {
                            return Err(manifest_error(
                                CODE_UNKNOWN_FIELD,
                                format!("{op_base}/resource/parent/{}", escape_pointer(key)),
                            ));
                        }
                    }
                    parent_type = Some(non_empty_string(
                        parent.get("type"),
                        &format!("{op_base}/resource/parent/type"),
                    )?);
                    let parent_id = parent.get("id").ok_or_else(|| {
                        manifest_error(CODE_INVALID_PLAN, format!("{op_base}/resource/parent/id"))
                    })?;
                    validate_reference_v4(
                        parent_id,
                        args,
                        context,
                        &format!("{op_base}/resource/parent/id"),
                    )?;
                }
                // The operation's resource shape must be declared, parent
                // included.
                if !resources
                    .iter()
                    .any(|rt| rt.r#type == r#type && rt.parent_type == parent_type)
                {
                    return Err(manifest_error(
                        CODE_INVALID_PLAN,
                        format!("{op_base}/resource"),
                    ));
                }
                // The template may only use {resource.id} and {parent.id},
                // and each exactly when the corresponding reference exists.
                let placeholders = brace_groups(&template);
                let remaining = template
                    .replace("{resource.id}", "")
                    .replace("{parent.id}", "");
                if remaining.contains(['{', '}'])
                    || placeholders
                        .iter()
                        .any(|p| *p != "{resource.id}" && *p != "{parent.id}")
                    || placeholders.contains(&"{resource.id}") != res.get("id").is_some()
                    || placeholders.contains(&"{parent.id}") != parent_type.is_some()
                {
                    return Err(manifest_error(
                        CODE_INVALID_PLAN,
                        format!("{op_base}/provider_resource_template"),
                    ));
                }
            }
        }
    }
    // Every declared capability must be used by some operation.
    if used.len() != caps.len() {
        return Err(manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "operations"]),
        ));
    }
    // resource_types without resource operations are meaningless.
    if !has_resource && !resources.is_empty() {
        return Err(manifest_error(
            CODE_INVALID_PLAN,
            tool_pointer(index, &["plan", "operations"]),
        ));
    }
    Ok(())
}

/// Validate one closed JSON-schema node of a plan (bounded subset).
fn validate_schema_node_v4(value: &Value, path: &str, depth: usize) -> Result<(), ManifestError> {
    if depth > MAX_SCHEMA_DEPTH {
        return Err(manifest_error(CODE_INVALID_PLAN, path));
    }
    let obj = value
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, path))?;
    match obj.get("type").and_then(Value::as_str) {
        Some("object") => {
            if obj.get("additionalProperties") != Some(&Value::Bool(false)) {
                return Err(manifest_error(CODE_INVALID_PLAN, path));
            }
            let properties = match obj.get("properties") {
                None => return Ok(()),
                Some(v) => v.as_object().ok_or_else(|| {
                    manifest_error(CODE_INVALID_TYPE, format!("{path}/properties"))
                })?,
            };
            if properties.len() > MAX_SCHEMA_PROPERTIES {
                return Err(manifest_error(
                    CODE_INVALID_PLAN,
                    format!("{path}/properties"),
                ));
            }
            for (key, child) in properties {
                validate_schema_node_v4(
                    child,
                    &format!("{path}/properties/{}", escape_pointer(key)),
                    depth + 1,
                )?;
            }
            Ok(())
        }
        Some("array") => {
            let max_items = obj
                .get("maxItems")
                .and_then(Value::as_u64)
                .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, format!("{path}/maxItems")))?;
            if max_items > MAX_SCHEMA_ITEMS {
                return Err(manifest_error(
                    CODE_INVALID_PLAN,
                    format!("{path}/maxItems"),
                ));
            }
            let items = obj
                .get("items")
                .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, format!("{path}/items")))?;
            validate_schema_node_v4(items, &format!("{path}/items"), depth + 1)
        }
        Some("string") | Some("number") | Some("integer") | Some("boolean") | Some("null") => {
            Ok(())
        }
        _ => Err(manifest_error(CODE_INVALID_PLAN, format!("{path}/type"))),
    }
}

/// Bound a provider_input tree: depth and node count.
fn bounded_value_v4(
    value: &Value,
    depth: usize,
    nodes: &mut usize,
    path: &str,
) -> Result<(), ManifestError> {
    *nodes += 1;
    if *nodes > MAX_BOUND_NODES || depth > MAX_BOUND_DEPTH {
        return Err(manifest_error(CODE_INVALID_PLAN, path));
    }
    match value {
        Value::Object(map) => {
            for child in map.values() {
                bounded_value_v4(child, depth + 1, nodes, path)?;
            }
        }
        Value::Array(items) => {
            for child in items {
                bounded_value_v4(child, depth + 1, nodes, path)?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// Validate one `{resource.id}`/`{parent.id}` argument or context reference.
fn validate_reference_v4(
    value: &Value,
    args: &Map<String, Value>,
    context: &Map<String, Value>,
    path: &str,
) -> Result<(), ManifestError> {
    let rf = value
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, path))?;
    for key in rf.keys() {
        if !REFERENCE_FIELDS.contains(&key.as_str()) {
            return Err(manifest_error(
                CODE_UNKNOWN_FIELD,
                format!("{path}/{}", escape_pointer(key)),
            ));
        }
    }
    let from = rf.get("from").and_then(Value::as_str);
    let (source, is_args) = match from {
        Some("args") => (args, true),
        Some("context") => (context, false),
        _ => return Err(manifest_error(CODE_INVALID_PLAN, format!("{path}/from"))),
    };
    let key = if is_args {
        let pointer = non_empty_string(rf.get("pointer"), &format!("{path}/pointer"))?;
        let rest = pointer
            .strip_prefix('/')
            .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, format!("{path}/pointer")))?;
        if rest.is_empty() || rest.contains('/') {
            return Err(manifest_error(CODE_INVALID_PLAN, format!("{path}/pointer")));
        }
        rest.to_owned()
    } else {
        non_empty_string(rf.get("field"), &format!("{path}/field"))?
    };
    if !is_args {
        // A context reference must name a required context property.
        let required = source
            .get("required")
            .and_then(Value::as_array)
            .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, format!("{path}/field")))?;
        if !required.iter().any(|v| v == &Value::String(key.clone())) {
            return Err(manifest_error(CODE_INVALID_PLAN, format!("{path}/field")));
        }
    }
    let properties = source
        .get("properties")
        .and_then(Value::as_object)
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, format!("{path}/properties")))?;
    let prop = properties
        .get(&key)
        .ok_or_else(|| manifest_error(CODE_INVALID_PLAN, format!("{path}/pointer")))?;
    let prop = prop
        .as_object()
        .ok_or_else(|| manifest_error(CODE_INVALID_TYPE, format!("{path}/pointer")))?;
    if prop.get("type") != rf.get("type") {
        return Err(manifest_error(CODE_INVALID_PLAN, format!("{path}/type")));
    }
    Ok(())
}

/// A v4 tool name: dot-separated segments of lowercase letters, digits and
/// underscores, at most 128 characters.
fn valid_v4_name(name: &str) -> bool {
    name.len() <= MAX_NAME_LEN
        && name.split('.').all(|segment| {
            !segment.is_empty()
                && segment
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
        })
}

/// A v4 source: lowercase letter first, then lowercase letters, digits and
/// underscores, at most 64 characters.
fn valid_v4_source(source: &str) -> bool {
    let mut chars = source.chars();
    match chars.next() {
        Some(c) if c.is_ascii_lowercase() => {}
        _ => return false,
    }
    source.len() <= MAX_SOURCE_LEN
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

/// Extract the `{...}` placeholder groups of a template, in order. Unclosed
/// braces yield no group.
fn brace_groups(template: &str) -> Vec<&str> {
    let mut groups = Vec::new();
    let mut rest = template;
    while let Some(start) = rest.find('{') {
        match rest[start..].find('}') {
            Some(end) => {
                groups.push(&rest[start..=start + end]);
                rest = &rest[start + end + 1..];
            }
            None => break,
        }
    }
    groups
}
