//! Snapshot-bound v4 exports and one-use native consent for lossy binary profiles.
use super::*;

const MAX_OUTPUT: u64 = 48 * 1024 * 1024;

#[derive(Clone, Debug)]
pub(crate) struct AnalyzedBinary {
    analysis: AnalyzedStructured,
    export_allowed: bool,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct BinaryLossConsent {
    source_sha256: String,
    manifest_digest: String,
    profile: String,
    output_dir: PathBuf,
}

#[derive(Serialize)]
pub(crate) struct BinaryPreview {
    sha256: String,
    size: u64,
}

fn error(code: &'static str) -> Value {
    safe_error_version(4, code, match code {
        "SOURCE_CHANGED" => "Исходный файл изменился. Проверьте его заново.",
        "LOSS_CONFIRMATION_REQUIRED" => "Подтвердите условия сохранения в системном диалоге.",
        "INCOMPLETE_COVERAGE" => "Документ содержит неподдерживаемые части.",
        "ANALYSIS_REQUIRED" => "Сначала повторно проверьте выбранный файл.",
        "RESOURCE_LIMIT" => "Файл превышает ограничение обработки.",
        _ => "Не удалось проверить запрос или результат обработки.",
    })
}

pub(crate) fn profile_for_path(path: &Path) -> Option<&'static str> {
    if has_extension(path, "xlsx") { Some("xlsx.cells.v1") }
    else if has_extension(path, "pdf") { Some("pdf.raster-pages.v1") }
    else if ["png", "jpg", "jpeg"].iter().any(|ext| has_extension(path, ext)) { Some("image.ocr.v1") }
    else { None }
}

fn loss(profile: &str) -> Option<&'static str> {
    match profile {
        "xlsx.cells.v1" => Some("xlsx-clean-workbook.v1"),
        "pdf.raster-pages.v1" => Some("pdf-raster-pages.v1"),
        "image.ocr.v1" => Some("image-reencode.v1"),
        _ => None,
    }
}

fn analysis_for(real: &Path, object: &Map<String, Value>, state: &BridgeState) -> Result<AnalyzedBinary, Value> {
    let entry = state.analyzed_binary.lock().map_err(|_| error("ANALYSIS_REQUIRED"))?
        .get(real).cloned().ok_or_else(|| error("ANALYSIS_REQUIRED"))?;
    let analysis = &entry.analysis;
    if !entry.export_allowed { return Err(error("INCOMPLETE_COVERAGE")); }
    if object.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str()) {
        return Err(error("SOURCE_CHANGED"));
    }
    if object.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str()) {
        return Err(error("MANIFEST_CHANGED"));
    }
    if object.get("profile").and_then(Value::as_str) != Some(analysis.profile.as_str()) {
        return Err(error("UNSUPPORTED_PROFILE"));
    }
    if !structured_with_manual(analysis, object) { return Err(error("INVALID_DECISIONS")); }
    Ok(entry)
}

pub(crate) fn validate_request(object: &mut Map<String, Value>, state: &BridgeState) -> Result<(), Value> {
    let export = match object.get("op").and_then(Value::as_str) {
        Some("analyze" | "geometry") if exact_keys(object, &["v", "op", "path"]) => false,
        Some("export") if exact_export_keys(object, &["v", "op", "path", "source_sha256", "profile", "manifest_digest", "output_dir", "decisions"]) => true,
        _ => return Err(error("INVALID_REQUEST")),
    };
    let text = object.get("path").and_then(Value::as_str).ok_or_else(|| error("INVALID_REQUEST"))?;
    let real = selected_path(text, state).map_err(|_| error("FILE_NOT_SELECTED"))?;
    let profile = profile_for_path(&real).ok_or_else(|| error("UNSUPPORTED_PROFILE"))?;
    object.insert("path".into(), json!(path_string(&real).map_err(|_| error("INVALID_REQUEST"))?));
    if object.contains_key("manual_areas") && profile != "image.ocr.v1" { return Err(error("INVALID_REQUEST")); }
    if export {
        if !["source_sha256", "manifest_digest"].iter().all(|key|
            object.get(*key).and_then(Value::as_str).is_some_and(is_hex_sha256))
            || object.get("profile").and_then(Value::as_str) != Some(profile) {
            return Err(error("INVALID_REQUEST"));
        }
        let folder = object.get("output_dir").and_then(Value::as_str).ok_or_else(|| error("INVALID_REQUEST"))?;
        let folder = selected_dir(folder, state).map_err(|_| error("OUTPUT_DIR_NOT_SELECTED"))?;
        object.insert("output_dir".into(), json!(path_string(&folder).map_err(|_| error("INVALID_REQUEST"))?));
        analysis_for(&real, object, state)?;
    }
    Ok(())
}

fn strings(value: Option<&Value>, maximum: usize) -> bool {
    value.and_then(Value::as_array).is_some_and(|items| items.len() <= maximum && items.iter().all(|v|
        v.as_str().is_some_and(|s| !s.is_empty() && s.len() <= 1024 && !s.contains('\0'))))
}

fn analyze_response(response: &Value, sha: &str, size: usize, profile: &str) -> Option<AnalyzedBinary> {
    let analysis = structured_bridge::validate_analyze_response_version(response, sha, size, profile, 4)?;
    if !strings(response.get("warnings"), 64)
        || !strings(response.get("document")?.get("block_codes"), 64)
        || !string_array_equals(response.get("declared_losses"), &[loss(profile)?]) { return None; }
    Some(AnalyzedBinary { analysis, export_allowed: response.get("document")?.get("export_allowed")?.as_bool()? })
}

const MAX_GEOMETRY_SIDE: u64 = 12_000;
const MAX_GEOMETRY_SURFACES: usize = 10_000;
const MAX_GEOMETRY_IMAGE_BYTES: usize = 6 * 1024 * 1024;

/// Display-only screenshot geometry. It can never authorise an edit; it is
/// still bound to the exact analysed snapshot and checked for sane shapes.
fn geometry_response_valid(response: &Value, sha: &str) -> bool {
    let Some(fields) = response.as_object() else { return false };
    if !exact_keys(fields, &["v", "ok", "geometry"]) || fields.get("v") != Some(&json!(4))
        || fields.get("ok") != Some(&Value::Bool(true)) { return false; }
    let Some(geometry) = fields.get("geometry").and_then(Value::as_object) else { return false };
    if !exact_keys(geometry, &["width", "height", "image_mime", "image_b64", "surfaces", "source_sha256"])
        || geometry.get("source_sha256").and_then(Value::as_str) != Some(sha) { return false; }
    let (Some(width), Some(height)) = (geometry.get("width").and_then(Value::as_u64),
        geometry.get("height").and_then(Value::as_u64)) else { return false };
    if !(1..=MAX_GEOMETRY_SIDE).contains(&width) || !(1..=MAX_GEOMETRY_SIDE).contains(&height) { return false; }
    let magic: &[u8] = match geometry.get("image_mime").and_then(Value::as_str) {
        Some("image/png") => b"\x89PNG\r\n\x1a\n",
        Some("image/jpeg") => b"\xff\xd8\xff",
        _ => return false,
    };
    let Some(encoded) = geometry.get("image_b64").and_then(Value::as_str) else { return false };
    if encoded.len() > MAX_GEOMETRY_IMAGE_BYTES * 4 / 3 + 4 { return false; }
    match BASE64_STANDARD.decode(encoded) {
        Ok(image) if image.len() <= MAX_GEOMETRY_IMAGE_BYTES && image.starts_with(magic) => {}
        _ => return false,
    }
    let Some(surfaces) = geometry.get("surfaces").and_then(Value::as_array) else { return false };
    if surfaces.len() > MAX_GEOMETRY_SURFACES { return false; }
    let mut ids = HashSet::new();
    for surface in surfaces {
        let Some(surface) = surface.as_object() else { return false };
        if !exact_keys(surface, &["id", "boxes"]) { return false; }
        let Some(id) = surface.get("id").and_then(Value::as_str) else { return false };
        if id.is_empty() || id.len() > 128 || !ids.insert(id) { return false; }
        let Some(boxes) = surface.get("boxes").and_then(Value::as_array) else { return false };
        if boxes.len() % 4 != 0 { return false; }
        for rect in boxes.chunks(4) {
            let Some(v) = rect.iter().map(Value::as_i64).collect::<Option<Vec<i64>>>() else { return false };
            let unmapped = v.iter().all(|n| *n == -1);
            let inside = v[0] >= 0 && v[1] >= 0 && v[0] < v[2] && v[1] < v[3]
                && v[2] as u64 <= width && v[3] as u64 <= height;
            if !unmapped && !inside { return false; }
        }
    }
    true
}

fn consume(real: &Path, analysis: &AnalyzedStructured, directory: &Path, state: &BridgeState) -> Result<(), Value> {
    let folder = state.selected_output_dir.lock().map_err(|_| error("LOSS_CONFIRMATION_REQUIRED"))?;
    let token = state.binary_loss_consents.lock().map_err(|_| error("LOSS_CONFIRMATION_REQUIRED"))?
        .remove(real).ok_or_else(|| error("LOSS_CONFIRMATION_REQUIRED"))?;
    if folder.as_deref() != Some(directory) || token.output_dir != directory
        || token.source_sha256 != analysis.source_sha256 || token.manifest_digest != analysis.manifest_digest
        || token.profile != analysis.profile { return Err(error("LOSS_CONFIRMATION_REQUIRED")); }
    Ok(())
}

pub(crate) async fn confirm_loss(app: &AppHandle, state: &BridgeState, path: &str, sha: &str,
    manifest: &str, profile: &str) -> Result<bool, String> {
    let failure = || "Сначала повторно проверьте файл и выберите папку сохранения.".to_owned();
    let real = selected_path(path, state).map_err(|_| failure())?;
    state.binary_loss_consents.lock().map_err(|_| failure())?.remove(&real);
    let entry = state.analyzed_binary.lock().map_err(|_| failure())?.get(&real).cloned().ok_or_else(failure)?;
    if !entry.export_allowed || profile_for_path(&real) != Some(profile)
        || entry.analysis.source_sha256 != sha || entry.analysis.manifest_digest != manifest { return Err(failure()); }
    let directory = state.selected_output_dir.lock().map_err(|_| failure())?.clone().ok_or_else(failure)?;
    let notice = match profile {
        "pdf.raster-pages.v1" => "PDF будет пересоздан как изображения страниц. Текстовый слой, формы, ссылки, вложения, метаданные и подписи не сохраняются. OCR может пропустить данные: проверьте страницы визуально. Сохранить?",
        "xlsx.cells.v1" => "Сохраняются обычные значения ячеек и структура листов. Комментарии, ссылки, свойства автора и именованные диапазоны удаляются. Формулы и сложные вложения не поддерживаются. Сохранить очищенную книгу?",
        "image.ocr.v1" => "Изображение будет сохранено в PNG без исходных метаданных. OCR может пропустить данные: проверьте изображение визуально. Сохранить?",
        _ => return Err(failure()),
    };
    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.dialog().message(notice).title("Условия сохранения")
        .kind(MessageDialogKind::Warning).buttons(MessageDialogButtons::OkCancel)
        .show(move |accepted| { let _ = sender.send(accepted); });
    if !receiver.await.map_err(|_| failure())? { return Ok(false); }
    if selected_path(path, state).map_err(|_| failure())? != real { return Err(failure()); }
    let bytes = read_docx_snapshot(&real).map_err(|_| failure())?;
    if format!("{:x}", Sha256::digest(&bytes)) != sha { return Err(failure()); }
    let analyses = state.analyzed_binary.lock().map_err(|_| failure())?;
    let current = analyses.get(&real).ok_or_else(failure)?;
    if !current.export_allowed || current.analysis.source_sha256 != sha
        || current.analysis.manifest_digest != manifest || current.analysis.profile != profile { return Err(failure()); }
    let selected = state.selected_output_dir.lock().map_err(|_| failure())?;
    if selected.as_ref() != Some(&directory) || directory.canonicalize().map_err(|_| failure())? != directory { return Err(failure()); }
    let mut tokens = state.binary_loss_consents.lock().map_err(|_| failure())?;
    if tokens.len() >= 128 { tokens.clear(); }
    tokens.insert(real, BinaryLossConsent {source_sha256:sha.to_owned(),manifest_digest:manifest.to_owned(),profile:profile.to_owned(),output_dir:directory});
    Ok(true)
}

fn hash_output(path: &Path) -> Result<BinaryPreview, &'static str> {
    let file = File::open(path).map_err(|_| "OUTPUT_UNAVAILABLE")?;
    if !file.metadata().map_err(|_| "OUTPUT_UNAVAILABLE")?.is_file() { return Err("OUTPUT_UNAVAILABLE"); }
    let mut bytes = Vec::new();
    file.take(MAX_OUTPUT + 1).read_to_end(&mut bytes).map_err(|_| "OUTPUT_UNAVAILABLE")?;
    if bytes.is_empty() || bytes.len() as u64 > MAX_OUTPUT { return Err("RESOURCE_LIMIT"); }
    Ok(BinaryPreview { sha256: format!("{:x}", Sha256::digest(&bytes)), size: bytes.len() as u64 })
}

pub(crate) fn read_verified(path: &str, state: &BridgeState) -> Result<BinaryPreview, String> {
    let real = canonical_file(Path::new(path)).map_err(str::to_owned)?;
    if profile_for_path(&real).is_none() { return Err("Требуется бинарный результат.".to_owned()); }
    let expected = registered_output_digest(&real, state).map_err(str::to_owned)?;
    let result = hash_output(&real).map_err(str::to_owned)?;
    if result.sha256 != expected {
        state.verified_outputs.lock().map_err(|_| "Список результатов недоступен.".to_owned())?.remove(&real);
        return Err("Результат изменился после экспорта.".to_owned());
    }
    Ok(result)
}

fn authorize(response: &Value, request: &Value, state: &BridgeState) -> Result<(), Value> {
    let fields = response.as_object().ok_or_else(|| error("ENGINE_PROTOCOL"))?;
    if !exact_keys(fields, &["v", "ok", "output"]) { return Err(error("ENGINE_PROTOCOL")); }
    let output = response.get("output").and_then(Value::as_object).ok_or_else(|| error("ENGINE_PROTOCOL"))?;
    if !exact_keys(output, &["path","sha256","profile","verified","reopened","source_sha256","manifest_digest","redacted","kept","residual_findings","declared_losses"]) { return Err(error("ENGINE_PROTOCOL")); }
    let real = selected_path(request["path"].as_str().unwrap_or_default(), state).map_err(|_| error("FILE_NOT_SELECTED"))?;
    let entry = analysis_for(&real, request.as_object().unwrap(), state)?;
    let analysis = &entry.analysis;
    let (redacted, kept) = request.get("decisions").and_then(decision_counts).ok_or_else(|| error("INVALID_DECISIONS"))?;
    if output.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str())
        || output.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str())
        || output.get("profile").and_then(Value::as_str) != Some(analysis.profile.as_str())
        || output.get("verified") != Some(&json!(true)) || output.get("reopened") != Some(&json!(true))
        || output.get("redacted").and_then(Value::as_u64) != Some(redacted)
        || output.get("kept").and_then(Value::as_u64) != Some(kept)
        || !output.get("residual_findings").and_then(Value::as_u64).is_some_and(|count| count <= 10000)
        || !string_array_equals(output.get("declared_losses"), &[loss(&analysis.profile).ok_or_else(|| error("ENGINE_PROTOCOL"))?]) { return Err(error("ENGINE_PROTOCOL")); }
    let out = output.get("path").and_then(Value::as_str).ok_or_else(|| error("ENGINE_PROTOCOL"))?;
    let out_real = canonical_file(Path::new(out)).map_err(|_| error("OUTPUT_UNAVAILABLE"))?;
    let extension = match analysis.profile.as_str() { "xlsx.cells.v1" => "xlsx", "pdf.raster-pages.v1" => "pdf", _ => "png" };
    if out_real == real || !has_extension(&out_real, extension)
        || !out_real.file_name().and_then(|v| v.to_str()).is_some_and(|name| valid_structured_output_name(name, extension)) { return Err(error("ENGINE_PROTOCOL")); }
    let folder = Path::new(request["output_dir"].as_str().unwrap_or_default());
    let selected = state.selected_output_dir.lock().map_err(|_| error("OUTPUT_DIR_CHANGED"))?;
    if selected.as_deref() != Some(folder) || out_real.parent() != Some(folder)
        || folder.canonicalize().map_err(|_| error("OUTPUT_DIR_CHANGED"))? != folder { return Err(error("OUTPUT_DIR_CHANGED")); }
    let checked = hash_output(&out_real).map_err(error)?;
    if output.get("sha256").and_then(Value::as_str) != Some(checked.sha256.as_str()) { return Err(error("OUTPUT_HASH_MISMATCH")); }
    let mut outputs = state.verified_outputs.lock().map_err(|_| error("ENGINE_PROTOCOL"))?;
    if outputs.len() >= 128 { outputs.clear(); }
    outputs.insert(out_real, checked.sha256);
    Ok(())
}

pub(crate) async fn process(app: &AppHandle, state: &BridgeState, request: &Value) -> Value {
    let path = Path::new(request["path"].as_str().unwrap_or_default());
    let analyze = request.get("op").and_then(Value::as_str) == Some("analyze");
    let geometry = request.get("op").and_then(Value::as_str) == Some("geometry");
    if geometry && profile_for_path(path) != Some("image.ocr.v1") { return error("UNSUPPORTED_PROFILE"); }
    if analyze {
        match state.analyzed_binary.lock() { Ok(mut map) => { map.remove(path); }, Err(_) => return error("ANALYSIS_REQUIRED") }
        match state.binary_loss_consents.lock() { Ok(mut map) => { map.remove(path); }, Err(_) => return error("ANALYSIS_REQUIRED") }
    }
    let raw = match read_docx_snapshot(path) { Ok(raw) => raw, Err(code) => return error(code) };
    let sha = format!("{:x}", Sha256::digest(&raw));
    if geometry {
        // Only for a file analysed in this session and unchanged since.
        match state.analyzed_binary.lock() {
            Ok(map) => match map.get(path) {
                Some(entry) if entry.analysis.source_sha256 == sha => {}
                Some(_) => return error("SOURCE_CHANGED"),
                None => return error("ANALYSIS_REQUIRED"),
            },
            Err(_) => return error("ANALYSIS_REQUIRED"),
        }
    } else if !analyze {
        if request.get("source_sha256").and_then(Value::as_str) != Some(sha.as_str()) { return error("SOURCE_CHANGED"); }
        let entry = match analysis_for(path, request.as_object().unwrap(), state) { Ok(entry) => entry, Err(e) => return e };
        if let Err(e) = consume(path, &entry.analysis, Path::new(request["output_dir"].as_str().unwrap_or_default()), state) { return e; }
    }
    let mut snapshot = request.clone();
    let object = snapshot.as_object_mut().unwrap();
    object.remove("path");
    object.insert("source_name".into(), json!(path.file_name().and_then(|v| v.to_str()).unwrap_or_default()));
    object.insert("source_bytes_b64".into(), json!(BASE64_STANDARD.encode(&raw)));
    let response = match send_to_sidecar(app, &snapshot).await { Ok(response) => response, Err(e) => return e };
    if response.get("ok") == Some(&json!(false)) {
        if !response.as_object().is_some_and(|obj| exact_keys(obj, &["v","ok","error"]))
            || !response.get("error").and_then(Value::as_object).is_some_and(|obj| exact_keys(obj, &["code","message"])
                && obj.get("code").and_then(Value::as_str).is_some_and(|v| !v.is_empty() && v.len() <= 128)
                && obj.get("message").and_then(Value::as_str).is_some_and(|v| v.len() <= 1024)) { return error("ENGINE_PROTOCOL"); }
        return response;
    }
    if geometry {
        if !geometry_response_valid(&response, &sha) { return error("ENGINE_PROTOCOL"); }
    } else if analyze {
        let profile = profile_for_path(path).unwrap_or_default();
        let entry = match analyze_response(&response, &sha, raw.len(), profile) { Some(entry) => entry, None => return error("ENGINE_PROTOCOL") };
        match state.analyzed_binary.lock() {
            Ok(mut map) => { if map.len() >= 128 { map.clear(); } map.insert(path.to_owned(), entry); },
            Err(_) => return error("ANALYSIS_REQUIRED"),
        }
    } else if let Err(e) = authorize(&response, request, state) { return e; }
    response
}

#[cfg(test)]
mod tests {
    use super::*;

    fn response(profile: &str, blocked: bool) -> Value {
        let surfaces = json!([{"id":"page:0","location":"/pdf/page/0","text":"😀 SECRET neighbor"}]);
        let digest = format!("{:x}",Sha256::digest(serde_json::to_vec(&surfaces).unwrap()));
        json!({"v":4,"ok":true,"document":{"sha256":"a".repeat(64),"size":10,"profile":profile,
            "coverage":if blocked {"incomplete"} else {"complete"},"export_allowed":!blocked,
            "block_codes":if blocked {vec!["UNMAPPED"]} else {vec![]}},"preview":"😀 SECRET neighbor",
            "surfaces":surfaces,"manifest_digest":digest,"findings":[],"declared_losses":[loss(profile).unwrap()],"warnings":["ocr-visual-review-required.v1"]})
    }

    #[test]
    fn analysis_binds_profile_source_manifest_and_declared_losses() {
        for profile in ["pdf.raster-pages.v1","xlsx.cells.v1","image.ocr.v1"] {
            let mut valid=response(profile,false);
            assert!(analyze_response(&valid,&"a".repeat(64),10,profile).is_some());
            assert!(analyze_response(&valid,&"b".repeat(64),10,profile).is_none());
            assert!(analyze_response(&valid,&"a".repeat(64),11,profile).is_none());
            valid["declared_losses"]=json!([]);
            assert!(analyze_response(&valid,&"a".repeat(64),10,profile).is_none());
            valid=response(profile,false);valid["surfaces"][0]["text"]=json!("changed");
            assert!(analyze_response(&valid,&"a".repeat(64),10,profile).is_none());
            valid=response(profile,false);valid["path"]=json!("extra");
            assert!(analyze_response(&valid,&"a".repeat(64),10,profile).is_none());
        }
    }

    fn geometry(sha: &str) -> Value {
        json!({"v":4,"ok":true,"geometry":{"width":100,"height":50,"image_mime":"image/png",
            "image_b64":BASE64_STANDARD.encode(b"\x89PNG\r\n\x1a\nxxxx"),"source_sha256":sha,
            "surfaces":[{"id":"image:ocr:l0001","boxes":[1,2,10,12,-1,-1,-1,-1]}]}})
    }

    #[test]
    fn geometry_is_bound_to_snapshot_and_shape_checked() {
        let sha = "a".repeat(64);
        assert!(geometry_response_valid(&geometry(&sha), &sha));
        assert!(!geometry_response_valid(&geometry(&sha), &"b".repeat(64)));
        let mut bad = geometry(&sha); bad["geometry"]["surfaces"][0]["boxes"] = json!([1,2,101,12]);
        assert!(!geometry_response_valid(&bad, &sha));
        bad = geometry(&sha); bad["geometry"]["surfaces"][0]["boxes"] = json!([1,2,10]);
        assert!(!geometry_response_valid(&bad, &sha));
        bad = geometry(&sha); bad["geometry"]["image_b64"] = json!(BASE64_STANDARD.encode(b"<svg/>"));
        assert!(!geometry_response_valid(&bad, &sha));
        bad = geometry(&sha); bad["geometry"]["extra"] = json!(1);
        assert!(!geometry_response_valid(&bad, &sha));
        bad = geometry(&sha);
        let duplicate = bad["geometry"]["surfaces"][0].clone();
        bad["geometry"]["surfaces"].as_array_mut().unwrap().push(duplicate);
        assert!(!geometry_response_valid(&bad, &sha));
    }

    #[test]
    fn incomplete_analysis_is_recorded_but_never_export_allowed() {
        let value=response("pdf.raster-pages.v1",true);
        assert!(!analyze_response(&value,&"a".repeat(64),10,"pdf.raster-pages.v1").unwrap().export_allowed);
        let mut forged=value;forged["document"]["export_allowed"]=json!(true);
        assert!(analyze_response(&forged,&"a".repeat(64),10,"pdf.raster-pages.v1").is_none());
    }

    #[test]
    fn manual_union_exact_ids_shapes_and_overlap() {
        let auto=HashSet::from(["auto".to_owned()]);
        let mut value=json!({"manual_redactions":[{"surface_id":"page:0","start":2,"end":8}],
            "decisions":[{"id":"auto","action":"keep"},{"id":"manual:page:0:2:8","action":"redact"}]});
        assert!(decisions_with_manual(&auto,value.as_object().unwrap()));
        assert_eq!(automatic_kept(&auto,&value),1);
        value["decisions"][1]["id"]=json!("manual:page:0:2:9");
        assert!(!decisions_with_manual(&auto,value.as_object().unwrap()));
        for range in [json!({"surface_id":"a","start":true,"end":2}),json!({"surface_id":"a","start":-1,"end":2}),
            json!({"surface_id":"a","start":2,"end":2}),json!({"surface_id":"a","start":0,"end":2,"replacement":"forged"})] {
            let v=json!({"manual_redactions":[range]});assert!(manual_ids(v.as_object().unwrap()).is_none());
        }
        let overlap=json!({"manual_redactions":[{"surface_id":"a","start":0,"end":3},{"surface_id":"a","start":2,"end":4}]});
        assert!(manual_ids(overlap.as_object().unwrap()).is_none());
    }

    #[test]
    fn native_consent_is_one_use_and_destination_bound() {
        let state=BridgeState::default();let source=PathBuf::from("source.pdf");let folder=PathBuf::from("destination");
        *state.selected_output_dir.lock().unwrap()=Some(folder.clone());
        let entry=analyze_response(&response("pdf.raster-pages.v1",false),&"a".repeat(64),10,"pdf.raster-pages.v1").unwrap();
        let token=BinaryLossConsent {source_sha256:entry.analysis.source_sha256.clone(),manifest_digest:entry.analysis.manifest_digest.clone(),profile:entry.analysis.profile.clone(),output_dir:folder.clone()};
        state.binary_loss_consents.lock().unwrap().insert(source.clone(),token.clone());
        assert!(consume(&source,&entry.analysis,&folder,&state).is_ok());
        assert!(consume(&source,&entry.analysis,&folder,&state).is_err());
        state.binary_loss_consents.lock().unwrap().insert(source.clone(),token);
        assert!(consume(&source,&entry.analysis,Path::new("other"),&state).is_err());
        assert!(state.binary_loss_consents.lock().unwrap().is_empty());
    }

    #[test]
    fn old_protocol_shapes_do_not_gain_binary_authority() {
        let mut value=response("pdf.raster-pages.v1",false);value["v"]=json!(3);
        assert!(analyze_response(&value,&"a".repeat(64),10,"pdf.raster-pages.v1").is_none());
        assert_eq!(profile_for_path(Path::new("sample.JPEG")),Some("image.ocr.v1"));
        assert_eq!(profile_for_path(Path::new("sample.txt")),None);
    }
}
