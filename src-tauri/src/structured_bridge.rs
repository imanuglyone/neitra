use std::{
    collections::{HashMap, HashSet},
    path::Path,
};

use base64::{engine::general_purpose::STANDARD as BASE64_STANDARD, Engine as _};
use serde::Serialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

pub(crate) const MAX_SOURCE_BYTES: u64 = 2 * 1024 * 1024;
pub(crate) const MAX_SURFACES: usize = 10_000;
pub(crate) const MAX_FINDINGS: usize = 10_000;
pub(crate) const MAX_PREVIEW_BYTES: usize = 4 * 1024 * 1024;

#[derive(Clone, Debug)]
pub(crate) struct AnalyzedStructured {
    pub(crate) source_sha256: String,
    pub(crate) profile: String,
    pub(crate) manifest_digest: String,
    pub(crate) finding_ids: HashSet<String>,
    pub(crate) finding_values: HashMap<String, String>,
}

#[derive(Serialize)]
struct CanonicalSurface<'a> {
    id: &'a str,
    location: &'a str,
    text: &'a str,
}

#[derive(Clone)]
struct SurfaceRange {
    start: usize,
    length: usize,
}

pub(crate) fn profile_for_path(path: &Path) -> Option<&'static str> {
    let extension = path.extension()?.to_str()?;
    if extension.eq_ignore_ascii_case("xml") {
        Some("xml.infoset.v1")
    } else if extension.eq_ignore_ascii_case("csv") {
        Some("csv.cells.v1")
    } else if extension.eq_ignore_ascii_case("json") {
        Some("json.tree.v1")
    } else {
        None
    }
}

pub(crate) fn loss_for_profile(profile: &str) -> Option<&'static str> {
    match profile {
        "xml.infoset.v1" => Some("xml-lexical-normalization.v1"),
        "csv.cells.v1" => Some("csv-lexical-normalization.v1"),
        "json.tree.v1" => Some("json-lexical-normalization.v1"),
        _ => None,
    }
}

pub(crate) fn snapshot_request(
    request: &Value,
    source_path: &Path,
    source_bytes: &[u8],
) -> Result<Value, &'static str> {
    if source_bytes.len() as u64 > MAX_SOURCE_BYTES {
        return Err("RESOURCE_LIMIT");
    }
    let source_name = source_path
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or("INVALID_REQUEST")?;
    if source_name.is_empty()
        || source_name == "."
        || source_name == ".."
        || source_name.contains('/')
        || source_name.contains('\\')
        || source_name.contains('\0')
        || source_name.len() > 255
        || profile_for_path(Path::new(source_name)).is_none()
    {
        return Err("INVALID_REQUEST");
    }
    let mut sidecar_request = request.clone();
    let object = sidecar_request.as_object_mut().ok_or("INVALID_REQUEST")?;
    object.remove("path");
    object.insert("source_name".into(), Value::String(source_name.to_owned()));
    object.insert(
        "source_bytes_b64".into(),
        Value::String(BASE64_STANDARD.encode(source_bytes)),
    );
    Ok(sidecar_request)
}

fn exact_keys(object: &Map<String, Value>, keys: &[&str]) -> bool {
    object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
}

fn is_hex_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn parse_index(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())
}

fn valid_location(value: &str, profile: &str) -> bool {
    match profile {
        "xml.infoset.v1" => {
            let mut segments = value.split('/').skip(1);
            if segments.next() != Some("xml") {
                return false;
            }
            segments.all(|segment| {
                segment
                    .strip_prefix('n')
                    .or_else(|| segment.strip_prefix('a'))
                    .is_some_and(parse_index)
            })
        }
        "csv.cells.v1" => {
            let mut segments = value.split('/').skip(1);
            segments.next() == Some("csv")
                && segments
                    .next()
                    .and_then(|segment| segment.strip_prefix('r'))
                    .is_some_and(parse_index)
                && segments
                    .next()
                    .and_then(|segment| segment.strip_prefix('c'))
                    .is_some_and(parse_index)
                && segments.next().is_none()
        }
        "json.tree.v1" => {
            let mut segments = value.split('/').skip(1);
            if segments.next() != Some("json") {
                return false;
            }
            segments.all(|segment| {
                segment
                    .strip_prefix('k')
                    .or_else(|| segment.strip_prefix('v'))
                    .or_else(|| segment.strip_prefix('i'))
                    .is_some_and(parse_index)
            })
        }
        _ => false,
    }
}

fn chars_to_bytes(text: &str) -> Vec<usize> {
    let mut result: Vec<usize> = text.char_indices().map(|(index, _)| index).collect();
    result.push(text.len());
    result
}

fn slice_chars<'a>(text: &'a str, boundaries: &[usize], start: usize, end: usize) -> Option<&'a str> {
    if start >= end || end >= boundaries.len() {
        return None;
    }
    text.get(*boundaries.get(start)?..*boundaries.get(end)?)
}

fn expected_finding_id(
    source_sha256: &str,
    surface_id: &str,
    category: &str,
    start: usize,
    end: usize,
    value: &str,
) -> String {
    let identity = format!(
        "{source_sha256}:{surface_id}:{category}:{start}:{end}:{value}"
    );
    let digest = Sha256::digest(identity.as_bytes());
    format!("{:x}", digest)[..24].to_owned()
}

pub(crate) fn validate_analyze_response(
    response: &Value, source_sha256: &str, source_size: usize, expected_profile: &str,
) -> Option<AnalyzedStructured> {
    validate_analyze_response_version(response, source_sha256, source_size, expected_profile, 3)
}

pub(crate) fn validate_analyze_response_version(
    response: &Value,
    source_sha256: &str,
    source_size: usize,
    expected_profile: &str,
    version: u64,
) -> Option<AnalyzedStructured> {
    let binary = version == 4;
    if !is_hex_sha256(source_sha256)
        || source_size as u64 > if binary { 10 * 1024 * 1024 } else { MAX_SOURCE_BYTES }
        || if binary { !matches!(expected_profile, "xlsx.cells.v1" | "pdf.raster-pages.v1" | "image.ocr.v1") } else { !matches!(expected_profile, "xml.infoset.v1" | "csv.cells.v1" | "json.tree.v1") }
    {
        return None;
    }
    let fields = response.as_object()?;
    if !exact_keys(
        fields,
        if binary { &["v", "ok", "document", "preview", "findings", "surfaces", "manifest_digest", "declared_losses", "warnings"] } else { &["v", "ok", "document", "preview", "findings", "surfaces", "manifest_digest"] },
    ) || fields.get("v") != Some(&json!(version))
        || fields.get("ok") != Some(&Value::Bool(true))
    {
        return None;
    }
    let document = fields.get("document")?.as_object()?;
    if !exact_keys(
        document,
        if binary { &["sha256", "size", "profile", "coverage", "export_allowed", "block_codes"] } else { &["sha256", "size", "profile", "coverage", "export_allowed"] },
    ) || document.get("sha256")?.as_str()? != source_sha256
        || document.get("size")?.as_u64()? != source_size as u64
        || document.get("profile")?.as_str()? != expected_profile
        || if binary {
            let blocked = !document.get("block_codes")?.as_array()?.is_empty();
            document.get("coverage")?.as_str()? != if blocked { "incomplete" } else { "complete" }
                || document.get("export_allowed")?.as_bool()? == blocked
        } else { document.get("coverage")?.as_str()? != "complete" || !document.get("export_allowed")?.as_bool()? }
    {
        return None;
    }
    let surfaces = fields.get("surfaces")?.as_array()?;
    if surfaces.len() > MAX_SURFACES {
        return None;
    }
    let preview = fields.get("preview")?.as_str()?;
    if preview.len() > MAX_PREVIEW_BYTES || preview.contains('\0') {
        return None;
    }

    let mut ids = HashSet::with_capacity(surfaces.len());
    let mut surface_ranges = HashMap::with_capacity(surfaces.len());
    let mut canonical = Vec::with_capacity(surfaces.len());
    let mut preview_parts = Vec::with_capacity(surfaces.len().saturating_mul(2));
    let mut cursor = 0usize;
    for (index, value) in surfaces.iter().enumerate() {
        let surface = value.as_object()?;
        if !exact_keys(surface, &["id", "location", "text"]) {
            return None;
        }
        let id = surface.get("id")?.as_str()?;
        let location = surface.get("location")?.as_str()?;
        let text = surface.get("text")?.as_str()?;
        if id.is_empty()
            || id.len() > if binary { 128 } else { 64 }
            || location.is_empty()
            || if binary { location.len() > 1024 || location.contains('\0') } else { !valid_location(location, expected_profile) }
            || text.contains('\0')
            || !ids.insert(id.to_owned())
        {
            return None;
        }
        if index > 0 {
            preview_parts.push("\n");
            cursor = cursor.checked_add(1)?;
        }
        let length = text.chars().count();
        surface_ranges.insert(
            id.to_owned(),
            SurfaceRange {
                start: cursor,
                length,
            },
        );
        preview_parts.push(text);
        cursor = cursor.checked_add(length)?;
        canonical.push(CanonicalSurface { id, location, text });
    }
    if preview_parts.concat() != preview {
        return None;
    }
    let calculated_manifest = serde_json::to_vec(&canonical)
        .ok()
        .map(|bytes| format!("{:x}", Sha256::digest(bytes)))?;
    let manifest_digest = fields.get("manifest_digest")?.as_str()?;
    if !is_hex_sha256(manifest_digest) || calculated_manifest != manifest_digest {
        return None;
    }

    let preview_boundaries = chars_to_bytes(preview);
    let preview_length = preview_boundaries.len().checked_sub(1)?;
    let findings = fields.get("findings")?.as_array()?;
    if findings.len() > MAX_FINDINGS {
        return None;
    }
    let mut finding_ids = HashSet::with_capacity(findings.len());
    let mut finding_values = HashMap::with_capacity(findings.len());
    let mut last_end = 0usize;
    for value in findings {
        let finding = value.as_object()?;
        if !exact_keys(
            finding,
            &[
                "id",
                "category",
                "start",
                "end",
                "value",
                "context",
                "confidence",
                "origin",
                "reason",
                "surface_id",
                "local_start",
                "local_end",
            ],
        ) {
            return None;
        }
        let id = finding.get("id")?.as_str()?;
        let category = finding.get("category")?.as_str()?;
        let start = usize::try_from(finding.get("start")?.as_u64()?).ok()?;
        let end = usize::try_from(finding.get("end")?.as_u64()?).ok()?;
        let local_start = usize::try_from(finding.get("local_start")?.as_u64()?).ok()?;
        let local_end = usize::try_from(finding.get("local_end")?.as_u64()?).ok()?;
        let finding_value = finding.get("value")?.as_str()?;
        let context = finding.get("context")?.as_str()?;
        let surface_id = finding.get("surface_id")?.as_str()?;
        let surface = surface_ranges.get(surface_id)?;
        if id.is_empty()
            || id.len() > 64
            || !matches!(
                category,
                "email"
                    | "phone"
                    | "inn"
                    | "snils"
                    | "person"
                    | "address"
                    | "passport"
                    | "birthdate"
                    | "account"
                    | "organization"
                    | "ogrn"
                    | "kpp"
                    | "document"
                    | "vehicle"
                    | "ip"
                    | "url"
            )
            || finding.get("confidence")?.as_str()? != "possible"
            || finding.get("origin")?.as_str()? != "visible_text"
            || finding.get("reason")?.as_str()?.is_empty()
            || context.chars().count() > 100
            || start >= end
            || start < last_end
            || end > preview_length
            || local_start >= local_end
            || local_end > surface.length
            || start != surface.start.checked_add(local_start)?
            || end != surface.start.checked_add(local_end)?
            || slice_chars(preview, &preview_boundaries, start, end)? != finding_value
            || expected_finding_id(
                source_sha256,
                surface_id,
                category,
                local_start,
                local_end,
                finding_value,
            ) != id
            || !finding_ids.insert(id.to_owned())
        {
            return None;
        }
        last_end = end;
        finding_values.insert(id.to_owned(), finding_value.to_owned());
    }

    Some(AnalyzedStructured {
        source_sha256: source_sha256.to_owned(),
        profile: expected_profile.to_owned(),
        manifest_digest: manifest_digest.to_owned(),
        finding_ids,
        finding_values,
    })
}

pub(crate) fn decisions_match(
    analysis: &AnalyzedStructured,
    decisions: Option<&Value>,
) -> bool {
    let Some(decisions) = decisions.and_then(Value::as_array) else {
        return false;
    };
    if decisions.len() != analysis.finding_ids.len() {
        return false;
    }
    let mut actions = HashMap::with_capacity(decisions.len());
    let mut repeated_values = HashMap::new();
    for value in decisions {
        let Some(decision) = value.as_object() else {
            return false;
        };
        if !exact_keys(decision, &["id", "action"]) {
            return false;
        }
        let Some(id) = decision.get("id").and_then(Value::as_str) else {
            return false;
        };
        let Some(action) = decision.get("action").and_then(Value::as_str) else {
            return false;
        };
        if !analysis.finding_ids.contains(id)
            || !matches!(action, "redact" | "keep")
            || actions.insert(id, action).is_some()
        {
            return false;
        }
        let Some(finding_value) = analysis.finding_values.get(id) else {
            return false;
        };
        if repeated_values
            .insert(finding_value.as_str(), action)
            .is_some_and(|previous| previous != action)
        {
            return false;
        }
    }
    actions.len() == analysis.finding_ids.len()
}

pub(crate) fn decision_counts(decisions: &Value) -> Option<(u64, u64)> {
    let decisions = decisions.as_array()?;
    let mut redacted = 0u64;
    let mut kept = 0u64;
    for value in decisions {
        match value.get("action")?.as_str()? {
            "redact" => redacted = redacted.checked_add(1)?,
            "keep" => kept = kept.checked_add(1)?,
            _ => return None,
        }
    }
    Some((redacted, kept))
}

pub(crate) fn valid_output_name(file_name: &str, extension: &str) -> bool {
    let expected_suffix = format!(".{extension}");
    let Some(stem) = file_name.strip_suffix(&expected_suffix) else {
        return false;
    };
    let Some(random) = stem.strip_prefix("neitra-") else {
        return false;
    };
    random.len() == 32
        && random
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[cfg(test)]
mod tests {
    use super::{
        decisions_match, expected_finding_id, loss_for_profile, profile_for_path, snapshot_request,
        validate_analyze_response, valid_output_name, AnalyzedStructured,
    };
    use serde_json::{json, Value};
    use sha2::{Digest, Sha256};
    use std::{
        collections::{HashMap, HashSet},
        path::Path,
    };

    fn source_sha() -> String {
        format!("{:x}", Sha256::digest(b"{\"x\":\"a@example.test\"}"))
    }

    fn source_size() -> usize {
        b"{\"x\":\"a@example.test\"}".len()
    }

    fn valid_response() -> Value {
        let source_sha256 = source_sha();
        let surface = json!({"id":"s0","location":"/json/v0","text":"a@example.test"});
        let surfaces = vec![surface];
        let manifest_bytes = serde_json::to_vec(&surfaces.iter().map(|value| {
            json!({
                "id": value["id"],
                "location": value["location"],
                "text": value["text"]
            })
        }).collect::<Vec<_>>()).expect("surface JSON");
        let manifest_digest = format!("{:x}", Sha256::digest(manifest_bytes));
        let identity = format!("{source_sha256}:s0:email:0:14:a@example.test");
        let id = format!("{:x}", Sha256::digest(identity.as_bytes()))[..24].to_owned();
        json!({
            "v":3,
            "ok":true,
            "document":{
                "sha256":source_sha256,
                "size":source_size(),
                "profile":"json.tree.v1",
                "coverage":"complete",
                "export_allowed":true
            },
            "preview":"a@example.test",
            "findings":[{
                "id":id,"category":"email","start":0,"end":14,
                "value":"a@example.test","context":"a@example.test",
                "confidence":"possible","origin":"visible_text","reason":"email.syntax.v1",
                "surface_id":"s0","local_start":0,"local_end":14
            }],
            "surfaces":surfaces,
            "manifest_digest":manifest_digest
        })
    }

    fn analysis() -> AnalyzedStructured {
        let response = valid_response();
        validate_analyze_response(
            &response,
            &source_sha(),
            source_size(),
            "json.tree.v1",
        ).expect("valid analyze response")
    }

    #[test]
    fn structured_profiles_are_limited_to_selected_formats() {
        assert_eq!(profile_for_path(Path::new("report.XML")), Some("xml.infoset.v1"));
        assert_eq!(profile_for_path(Path::new("report.csv")), Some("csv.cells.v1"));
        assert_eq!(profile_for_path(Path::new("report.json")), Some("json.tree.v1"));
        assert_eq!(profile_for_path(Path::new("report.docx")), None);
        assert_eq!(loss_for_profile("csv.cells.v1"), Some("csv-lexical-normalization.v1"));
    }

    #[test]
    fn snapshot_request_removes_path_and_binds_name_and_bytes() {
        let request = json!({"v":3,"op":"analyze","path":"source.json"});
        let result = snapshot_request(&request, Path::new("folder/source.json"), b"{}")
            .expect("snapshot");
        assert!(result.get("path").is_none());
        assert_eq!(result["source_name"], "source.json");
        assert_eq!(result["source_bytes_b64"], "e30=");
    }

    #[test]
    fn analyze_response_requires_matching_manifest_and_global_local_spans() {
        let response = valid_response();
        assert!(validate_analyze_response(
            &response,
            &source_sha(),
            source_size(),
            "json.tree.v1"
        ).is_some());

        let mut altered = response.clone();
        altered["findings"][0]["start"] = json!(1);
        assert!(validate_analyze_response(
            &altered,
            &source_sha(),
            source_size(),
            "json.tree.v1"
        ).is_none());

        let mut altered = response.clone();
        altered["manifest_digest"] = json!("0".repeat(64));
        assert!(validate_analyze_response(
            &altered,
            &source_sha(),
            source_size(),
            "json.tree.v1"
        ).is_none());

        let mut altered = response;
        altered["surfaces"][0]["location"] = json!("/json/private@example.test");
        assert!(validate_analyze_response(
            &altered,
            &source_sha(),
            source_size(),
            "json.tree.v1"
        ).is_none());
    }

    #[test]
    fn structured_v3_accepts_supported_detector_categories_and_rejects_unknown() {
        for category in [
            "email", "phone", "inn", "snils", "person", "address", "passport",
            "birthdate", "account", "organization", "ogrn", "kpp", "document", "vehicle", "ip", "url",
        ] {
            let mut response = valid_response();
            response["findings"][0]["category"] = json!(category);
            response["findings"][0]["id"] = json!(expected_finding_id(
                &source_sha(), "s0", category, 0, 14, "a@example.test",
            ));
            assert!(validate_analyze_response(
                &response,
                &source_sha(),
                source_size(),
                "json.tree.v1"
            ).is_some(), "category should be accepted: {category}");
        }

        let mut response = valid_response();
        response["findings"][0]["category"] = json!("unknown_category");
        response["findings"][0]["id"] = json!(expected_finding_id(
            &source_sha(),
            "s0",
            "unknown_category",
            0,
            14,
            "a@example.test",
        ));
        assert!(validate_analyze_response(
            &response,
            &source_sha(),
            source_size(),
            "json.tree.v1"
        ).is_none());
    }

    #[test]
    fn decisions_bind_exact_findings_and_duplicate_values() {
        let analysis = analysis();
        let id = analysis.finding_ids.iter().next().expect("finding id");
        assert!(decisions_match(&analysis, Some(&json!([{"id":id,"action":"redact"}]))));
        assert!(!decisions_match(&analysis, Some(&json!([]))));
        assert!(!decisions_match(&analysis, Some(&json!([{"id":"other","action":"keep"}]))));

        let duplicate = AnalyzedStructured {
            source_sha256: "a".repeat(64),
            profile: "json.tree.v1".into(),
            manifest_digest: "b".repeat(64),
            finding_ids: HashSet::from(["one".to_owned(), "two".to_owned()]),
            finding_values: HashMap::from([
                ("one".to_owned(), "same@example.test".to_owned()),
                ("two".to_owned(), "same@example.test".to_owned()),
            ]),
        };
        assert!(!decisions_match(&duplicate, Some(&json!([
            {"id":"one","action":"redact"},
            {"id":"two","action":"keep"}
        ]))));
    }

    #[test]
    fn output_name_requires_random_same_extension_shape() {
        assert!(valid_output_name("neitra-0123456789abcdef0123456789abcdef.json", "json"));
        assert!(!valid_output_name("neitra-result.json", "json"));
        assert!(!valid_output_name("neitra-0123456789abcdef0123456789abcdef.xml", "json"));
        assert!(!valid_output_name("neitra-0123456789ABCDEF0123456789ABCDEF.json", "json"));
    }
}
