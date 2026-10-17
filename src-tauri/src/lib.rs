use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::{Read, Take},
    path::{Path, PathBuf},
    sync::Mutex,
    time::Duration,
};

use base64::{engine::general_purpose::STANDARD as BASE64_STANDARD, Engine as _};
use serde::Serialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_dialog::{DialogExt, FilePath, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_shell::{process::CommandEvent, ShellExt};
use tokio::{sync::Mutex as AsyncMutex, time::Instant};

mod binary_bridge;
mod structured_bridge;
use structured_bridge::{
    decision_counts, decisions_match as structured_decisions_match, loss_for_profile,
    profile_for_path as structured_profile_for_path,
    snapshot_request as structured_snapshot_request,
    validate_analyze_response as valid_structured_analyze_response,
    valid_output_name as valid_structured_output_name, AnalyzedStructured,
    MAX_FINDINGS as MAX_STRUCTURED_FINDINGS, MAX_SOURCE_BYTES as MAX_STRUCTURED_SOURCE_BYTES,
};

const MAX_REQUEST_FRAME: usize = 16 * 1024 * 1024;
const MAX_RESPONSE_FRAME: usize = 8 * 1024 * 1024;
const MAX_DOCX_SOURCE_BYTES: u64 = 10 * 1024 * 1024;
const MAX_PREVIEW: u64 = 1024 * 1024;
const MAX_VERIFIED_OUTPUT: u64 = 12 * 1024 * 1024;
const MAX_STRUCTURED_OUTPUT_PREVIEW: u64 = 8 * 1024 * 1024;
const ENGINE_TIMEOUT: Duration = Duration::from_secs(60);
const DOCX_INVENTORY_PROFILE: &str = "docx.inventory-only.v1";
const DOCX_OUTPUT_PROFILE: &str = "docx.word-text-to-txt.v2";
const DOCX_LOSS_POLICY: &str = "docx-to-plain-text.v1";
// Rust grants the loss policy only after a native, one-use confirmation.
// The engine independently rejects every uninspected ZIP part or unverified output.
const DOCX_EXPORT_ENABLED: bool = true;

#[derive(Clone, Debug, Eq, PartialEq)]
struct ExpectedPart {
    structural_path: String,
    kind: String,
    coverage: String,
    extractor: String,
    detected_type: Option<String>,
}

#[derive(Clone, Debug)]
struct AnalyzedDocx {
    source_sha256: String,
    manifest_digest: String,
    export_allowed: bool,
    finding_ids: HashSet<String>,
    parts: HashMap<String, ExpectedPart>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct DocxLossConsent {
    source_sha256: String,
    manifest_digest: String,
    output_dir: PathBuf,
}

#[derive(Default)]
struct BridgeState {
    selected_files: Mutex<HashSet<PathBuf>>,
    selected_output_dir: Mutex<Option<PathBuf>>,
    verified_outputs: Mutex<HashMap<PathBuf, String>>,
    analyzed_docx: Mutex<HashMap<PathBuf, AnalyzedDocx>>,
    analyzed_structured: Mutex<HashMap<PathBuf, AnalyzedStructured>>,
    docx_loss_consents: Mutex<HashMap<PathBuf, DocxLossConsent>>,
    analyzed_binary: Mutex<HashMap<PathBuf, binary_bridge::AnalyzedBinary>>,
    binary_loss_consents: Mutex<HashMap<PathBuf, binary_bridge::BinaryLossConsent>>,
    engine_queue: AsyncMutex<()>,
}

#[derive(Serialize)]
struct Preview {
    text: String,
    sha256: String,
}

fn safe_error(code: &'static str, message: &'static str) -> Value {
    safe_error_version(1, code, message)
}

fn safe_error_version(version: u64, code: &'static str, message: &'static str) -> Value {
    json!({"v": version, "ok": false, "error": {"code": code, "message": message}})
}

fn canonical_file(path: &Path) -> Result<PathBuf, &'static str> {
    let real = path.canonicalize().map_err(|_| "Файл недоступен.")?;
    if !real.is_file() {
        return Err("Выберите обычный файл.");
    }
    if !["txt", "docx", "xml", "csv", "json", "pdf", "xlsx", "png", "jpg", "jpeg"]
        .iter()
        .any(|extension| has_extension(&real, extension))
    {
        return Err("Поддерживаются TXT, DOCX, XML, CSV, JSON, PDF, XLSX, PNG и JPEG.");
    }
    Ok(real)
}

fn has_extension(path: &Path, expected: &str) -> bool {
    path.extension()
        .and_then(|extension| extension.to_str())
        .is_some_and(|extension| extension.eq_ignore_ascii_case(expected))
}

fn canonical_txt(path: &Path) -> Result<PathBuf, &'static str> {
    let real = canonical_file(path)?;
    if !has_extension(&real, "txt") {
        return Err("Сейчас поддерживается только TXT UTF-8.");
    }
    Ok(real)
}

fn path_string(path: &Path) -> Result<String, &'static str> {
    path.to_str()
        .map(ToOwned::to_owned)
        .ok_or("Путь содержит неподдерживаемые символы.")
}

fn selected_path(path: &str, state: &BridgeState) -> Result<PathBuf, &'static str> {
    let real = canonical_file(Path::new(path))?;
    let selected = state
        .selected_files
        .lock()
        .map_err(|_| "Список выбранных файлов недоступен.")?;
    if !selected.contains(&real) {
        return Err("Выберите этот файл через диалог приложения.");
    }
    Ok(real)
}

fn read_docx_snapshot(path: &Path) -> Result<Vec<u8>, &'static str> {
    let file = File::open(path).map_err(|_| "READ_FAILED")?;
    let metadata = file.metadata().map_err(|_| "READ_FAILED")?;
    if !metadata.is_file() {
        return Err("UNSUPPORTED_PROFILE");
    }
    if metadata.len() > MAX_DOCX_SOURCE_BYTES {
        return Err("RESOURCE_LIMIT");
    }
    let mut bytes = Vec::with_capacity(metadata.len() as usize);
    file.take(MAX_DOCX_SOURCE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "READ_FAILED")?;
    if bytes.len() as u64 > MAX_DOCX_SOURCE_BYTES {
        return Err("RESOURCE_LIMIT");
    }
    Ok(bytes)
}

fn read_structured_snapshot(path: &Path) -> Result<Vec<u8>, &'static str> {
    let file = File::open(path).map_err(|_| "READ_FAILED")?;
    let metadata = file.metadata().map_err(|_| "READ_FAILED")?;
    if !metadata.is_file() {
        return Err("UNSUPPORTED_PROFILE");
    }
    if metadata.len() > MAX_STRUCTURED_SOURCE_BYTES {
        return Err("RESOURCE_LIMIT");
    }
    let mut bytes = Vec::with_capacity(metadata.len() as usize);
    file.take(MAX_STRUCTURED_SOURCE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "READ_FAILED")?;
    if bytes.len() as u64 > MAX_STRUCTURED_SOURCE_BYTES {
        return Err("RESOURCE_LIMIT");
    }
    Ok(bytes)
}

fn v2_sidecar_snapshot_request(
    request: &Value,
    source_path: &Path,
    source_bytes: &[u8],
) -> Result<Value, &'static str> {
    if source_bytes.len() as u64 > MAX_DOCX_SOURCE_BYTES {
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
        || !has_extension(Path::new(source_name), "docx")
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

fn selected_dir(path: &str, state: &BridgeState) -> Result<PathBuf, &'static str> {
    let real = Path::new(path)
        .canonicalize()
        .map_err(|_| "Папка сохранения недоступна.")?;
    if !real.is_dir() {
        return Err("Выберите существующую папку сохранения.");
    }
    let selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| "Папка сохранения недоступна.")?;
    if selected.as_ref() != Some(&real) {
        return Err("Выберите папку сохранения через диалог приложения.");
    }
    Ok(real)
}

#[tauri::command]
async fn select_files(
    app: AppHandle,
    state: State<'_, BridgeState>,
) -> Result<Vec<String>, String> {
    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.dialog()
        .file()
        .add_filter("Документы и изображения", &["txt", "docx", "xml", "csv", "json", "pdf", "xlsx", "png", "jpg", "jpeg"])
        .pick_files(move |paths| {
            let _ = sender.send(paths);
        });
    let paths = receiver
        .await
        .map_err(|_| "Не удалось открыть диалог выбора файлов.".to_owned())?
        .unwrap_or_default();

    let mut chosen = Vec::new();
    for path in paths {
        let FilePath::Path(path) = path else { continue };
        let real = canonical_file(&path).map_err(str::to_owned)?;
        chosen.push(real);
    }
    let mut selected = state
        .selected_files
        .lock()
        .map_err(|_| "Список выбранных файлов недоступен.".to_owned())?;
    for path in &chosen {
        selected.insert(path.clone());
    }
    chosen
        .iter()
        .map(|path| path_string(path).map_err(str::to_owned))
        .collect()
}

const MAX_PASTED_BYTES: usize = 64 * 1024 * 1024;
const PASTE_DIR_PREFIX: &str = "neitra-paste-";

fn paste_dir() -> PathBuf {
    std::env::temp_dir().join(format!("{PASTE_DIR_PREFIX}{}", std::process::id()))
}

/// Pasted data never outlives the app: remove our own folder on exit and any
/// stale folder of a crashed run (older than one hour) at startup.
fn cleanup_paste_dirs(stale_only: bool) {
    let Ok(entries) = std::fs::read_dir(std::env::temp_dir()) else { return };
    let own = paste_dir();
    for entry in entries.flatten() {
        let path = entry.path();
        let is_ours = path
            .file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| name.starts_with(PASTE_DIR_PREFIX));
        if !is_ours || !path.is_dir() {
            continue;
        }
        if stale_only {
            if path == own {
                continue;
            }
            let old = entry
                .metadata()
                .and_then(|meta| meta.modified())
                .ok()
                .and_then(|modified| modified.elapsed().ok())
                .is_some_and(|age| age.as_secs() > 3600);
            if !old {
                continue;
            }
        }
        let _ = std::fs::remove_dir_all(&path);
    }
}

fn sanitize_pasted_name(name: &str) -> Option<String> {
    let base = name.rsplit(['/', '\\']).next().unwrap_or_default().trim();
    let cleaned: String = base
        .chars()
        .map(|c| if c.is_control() || "<>:\"|?*".contains(c) { '_' } else { c })
        .collect();
    let cleaned = cleaned.trim_matches(|c: char| c == '.' || c == ' ').to_owned();
    if cleaned.is_empty() || cleaned.len() > 150 {
        return None;
    }
    Some(cleaned)
}

/// Accepts a file that arrived through Ctrl+V (clipboard image or a file copied
/// in Explorer). The bytes are stored in an app-owned temporary folder and then
/// registered exactly like a file chosen in the native dialog.
#[tauri::command]
async fn paste_file(
    state: State<'_, BridgeState>,
    name: String,
    data_b64: String,
) -> Result<String, String> {
    let name = sanitize_pasted_name(&name).ok_or("Недопустимое имя вставленного файла.")?;
    if data_b64.len() > MAX_PASTED_BYTES / 3 * 4 + 8 {
        return Err("Вставленный файл слишком большой.".to_owned());
    }
    let bytes = BASE64_STANDARD
        .decode(data_b64.as_bytes())
        .map_err(|_| "Не удалось прочитать вставленные данные.".to_owned())?;
    if bytes.is_empty() || bytes.len() > MAX_PASTED_BYTES {
        return Err("Вставленный файл пуст или слишком большой.".to_owned());
    }
    let dir = paste_dir();
    std::fs::create_dir_all(&dir).map_err(|_| "Не удалось подготовить временную папку.".to_owned())?;
    static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let seq = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let holder = dir.join(format!("{seq:03}"));
    std::fs::create_dir_all(&holder).map_err(|_| "Не удалось подготовить временную папку.".to_owned())?;
    let target = holder.join(&name);
    std::fs::write(&target, &bytes).map_err(|_| "Не удалось сохранить вставленный файл.".to_owned())?;
    let real = match canonical_file(&target) {
        Ok(real) => real,
        Err(message) => {
            let _ = std::fs::remove_file(&target);
            return Err(message.to_owned());
        }
    };
    state
        .selected_files
        .lock()
        .map_err(|_| "Список выбранных файлов недоступен.".to_owned())?
        .insert(real.clone());
    path_string(&real).map_err(str::to_owned)
}

#[tauri::command]
async fn select_output_dir(
    app: AppHandle,
    state: State<'_, BridgeState>,
) -> Result<Option<String>, String> {
    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.dialog().file().pick_folder(move |path| {
        let _ = sender.send(path);
    });
    let path = receiver
        .await
        .map_err(|_| "Не удалось открыть диалог выбора папки.".to_owned())?;
    let Some(FilePath::Path(path)) = path else {
        return Ok(None);
    };
    let real = path
        .canonicalize()
        .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
    if !real.is_dir() {
        return Err("Выберите существующую папку сохранения.".to_owned());
    }
    let display = path_string(&real).map_err(str::to_owned)?;
    let mut selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
    if selected.as_ref() != Some(&real) {
        state
            .verified_outputs
            .lock()
            .map_err(|_| "Список результатов недоступен.".to_owned())?
            .clear();
    }
    // Selecting a destination again revokes any pending loss consent.
    state
        .docx_loss_consents
        .lock()
        .map_err(|_| "Согласие на потерю оформления недоступно.".to_owned())?
        .clear();
    state.binary_loss_consents.lock()
        .map_err(|_| "Согласие недоступно.".to_owned())?.clear();
    *selected = Some(real);
    Ok(Some(display))
}

#[tauri::command]
async fn confirm_docx_loss(
    app: AppHandle,
    state: State<'_, BridgeState>,
    source_path: String,
    source_sha256: String,
    manifest_digest: String,
) -> Result<bool, String> {
    if !is_hex_sha256(&source_sha256) || !is_hex_sha256(&manifest_digest) {
        return Err("Сначала повторно проверьте выбранный DOCX.".to_owned());
    }
    let real = selected_path(&source_path, &state).map_err(str::to_owned)?;
    if !has_extension(&real, "docx") {
        return Err("Подтверждение доступно только для выбранного DOCX.".to_owned());
    }

    // A new dialog replaces any unconsumed acceptance for this source.
    state
        .docx_loss_consents
        .lock()
        .map_err(|_| "Согласие на потерю оформления недоступно.".to_owned())?
        .remove(&real);

    let analysis = state
        .analyzed_docx
        .lock()
        .map_err(|_| "Состояние анализа недоступно.".to_owned())?
        .get(&real)
        .cloned()
        .ok_or_else(|| "Сначала повторно проверьте выбранный DOCX.".to_owned())?;
    if !analysis.export_allowed
        || analysis.source_sha256 != source_sha256
        || analysis.manifest_digest != manifest_digest
    {
        return Err("Анализ DOCX изменился. Проверьте файл заново.".to_owned());
    }
    let output_dir = {
        let selected = state
            .selected_output_dir
            .lock()
            .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
        let path = selected
            .as_ref()
            .ok_or_else(|| "Сначала выберите папку сохранения.".to_owned())?;
        let canonical = path
            .canonicalize()
            .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
        if !canonical.is_dir() || canonical != *path {
            return Err("Сначала выберите существующую папку сохранения.".to_owned());
        }
        canonical
    };
    let canonical_source = path_string(&real).map_err(str::to_owned)?;

    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.dialog()
        .message("Этот профиль сохраняет текст DOCX в TXT. Оформление, изображения, стили и свойства документа будут исключены. Исходный DOCX останется без изменений. Продолжить экспорт?")
        .kind(MessageDialogKind::Warning)
        .title("Подтверждение потери оформления")
        .buttons(MessageDialogButtons::OkCancelCustom(
            "Продолжить экспорт".to_owned(),
            "Отмена".to_owned(),
        ))
        .show(move |accepted| {
            let _ = sender.send(accepted);
        });
    let accepted = receiver
        .await
        .map_err(|_| "Не удалось получить ответ системного диалога.".to_owned())?;
    if !accepted {
        return Ok(false);
    }

    let current_source = selected_path(&canonical_source, &state).map_err(str::to_owned)?;
    if current_source != real {
        return Err("Выбранный DOCX изменился. Проверьте файл заново.".to_owned());
    }
    // Hold the analyzed record until the consent is stored so reanalysis cannot
    // race the native dialog and mint a token for an older result.
    let analyses = state
        .analyzed_docx
        .lock()
        .map_err(|_| "Состояние анализа недоступно.".to_owned())?;
    let current_analysis = analyses
        .get(&real)
        .ok_or_else(|| "Сначала повторно проверьте выбранный DOCX.".to_owned())?;
    if !current_analysis.export_allowed
        || current_analysis.source_sha256 != source_sha256
        || current_analysis.manifest_digest != manifest_digest
    {
        return Err("Анализ DOCX изменился. Проверьте файл заново.".to_owned());
    }
    let selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
    let canonical_output_dir = output_dir
        .canonicalize()
        .map_err(|_| "Папка сохранения недоступна.".to_owned())?;
    if selected.as_ref() != Some(&output_dir)
        || !canonical_output_dir.is_dir()
        || canonical_output_dir != output_dir
    {
        return Err("Папка сохранения изменилась. Выберите её и подтвердите экспорт заново.".to_owned());
    }
    let mut consents = state
        .docx_loss_consents
        .lock()
        .map_err(|_| "Согласие на потерю оформления недоступно.".to_owned())?;
    if consents.len() >= 128 && !consents.contains_key(&real) {
        consents.clear();
    }
    consents.insert(
        real,
        DocxLossConsent {
            source_sha256,
            manifest_digest,
            output_dir,
        },
    );
    Ok(true)
}

#[tauri::command]
async fn read_preview(path: String, state: State<'_, BridgeState>) -> Result<Preview, String> {
    let real = selected_path(&path, &state).map_err(str::to_owned)?;
    if !has_extension(&real, "txt") {
        return Err("Предпросмотр этого формата доступен после анализа.".to_owned());
    }
    // Bound the read even when the file changes between metadata checks and opening.
    let file = File::open(&real).map_err(|_| "Файл недоступен.".to_owned())?;
    let mut bytes = Vec::new();
    let mut limited: Take<File> = file.take(MAX_PREVIEW + 1);
    limited
        .read_to_end(&mut bytes)
        .map_err(|_| "Файл недоступен.".to_owned())?;
    if bytes.len() as u64 > MAX_PREVIEW {
        return Err("Файл превышает предел предпросмотра 1 МиБ.".to_owned());
    }
    // Preserve U+FEFF if the original has a UTF-8 BOM: Python finding offsets
    // count code points in the decoded original, including that first character.
    let digest = format!("{:x}", Sha256::digest(&bytes));
    let text = String::from_utf8(bytes)
        .map_err(|_| "Файл не является текстом UTF-8.".to_owned())?;
    Ok(Preview { text, sha256: digest })
}

fn registered_output_digest(path: &Path, state: &BridgeState) -> Result<String, &'static str> {
    state
        .verified_outputs
        .lock()
        .map_err(|_| "OUTPUT_STATE_UNAVAILABLE")?
        .get(path)
        .cloned()
        .ok_or("OUTPUT_NOT_REGISTERED")
}

#[tauri::command]
async fn read_verified_output(
    path: String,
    state: State<'_, BridgeState>,
) -> Result<Preview, String> {
    let real = canonical_file(Path::new(&path))
        .map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    let expected = registered_output_digest(&real, &state)
        .map_err(|_| "Результат не был подтверждён в этом сеансе.".to_owned())?;
    // The digest is checked against the bytes from the opened handle; a path
    // substitution after canonicalization cannot disclose different content.
    let file = File::open(&real).map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    let preview_limit = if ["xml", "csv", "json"]
        .iter()
        .any(|extension| has_extension(&real, extension))
    {
        MAX_STRUCTURED_OUTPUT_PREVIEW
    } else {
        MAX_PREVIEW
    };
    let mut bytes = Vec::new();
    file.take(preview_limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    if bytes.len() as u64 > preview_limit {
        return Err("Результат превышает предел просмотра.".to_owned());
    }
    let digest = format!("{:x}", Sha256::digest(&bytes));
    if digest != expected {
        state
            .verified_outputs
            .lock()
            .map_err(|_| "Список результатов недоступен.".to_owned())?
            .remove(&real);
        return Err("Результат изменился после экспорта.".to_owned());
    }
    let text = String::from_utf8(bytes)
        .map_err(|_| "Результат не является текстом UTF-8.".to_owned())?;
    Ok(Preview { text, sha256: digest })
}

fn is_hex_sha256(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn verify_output_bytes(path: &Path) -> Result<String, &'static str> {
    let file = File::open(path).map_err(|_| "OUTPUT_UNAVAILABLE")?;
    let mut bytes = Vec::new();
    file.take(MAX_VERIFIED_OUTPUT + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "OUTPUT_UNAVAILABLE")?;
    if bytes.len() as u64 > MAX_VERIFIED_OUTPUT {
        return Err("OUTPUT_TOO_LARGE");
    }
    let text = std::str::from_utf8(&bytes).map_err(|_| "OUTPUT_NOT_UTF8")?;
    if text.chars().any(|ch| {
        (ch < ' ' && !matches!(ch, '\t' | '\n' | '\r')) || ch == '\u{7f}'
    }) {
        return Err("OUTPUT_TEXT_INVALID");
    }
    Ok(format!("{:x}", Sha256::digest(&bytes)))
}

fn consume_docx_loss_consent(
    source_path: &Path,
    source_sha256: &str,
    manifest_digest: &str,
    output_dir: &Path,
    state: &BridgeState,
) -> Result<(), &'static str> {
    // Keep the destination lock while removing the token, matching the lock
    // order used when a folder selection revokes pending consent.
    let selected_dir = state
        .selected_output_dir
        .lock()
        .map_err(|_| "LOSS_CONFIRMATION_REQUIRED")?;
    let mut consents = state
        .docx_loss_consents
        .lock()
        .map_err(|_| "LOSS_CONFIRMATION_REQUIRED")?;
    let consent = consents
        .remove(source_path)
        .ok_or("LOSS_CONFIRMATION_REQUIRED")?;
    if selected_dir.as_deref() != Some(output_dir)
        || consent.source_sha256 != source_sha256
        || consent.manifest_digest != manifest_digest
        || consent.output_dir.as_path() != output_dir
    {
        return Err("LOSS_CONFIRMATION_REQUIRED");
    }
    Ok(())
}

fn invalidate_docx_analysis(path: &Path, state: &BridgeState) -> Result<(), &'static str> {
    state
        .analyzed_docx
        .lock()
        .map_err(|_| "ANALYSIS_STATE_UNAVAILABLE")?
        .remove(path);
    state
        .docx_loss_consents
        .lock()
        .map_err(|_| "CONSENT_STATE_UNAVAILABLE")?
        .remove(path);
    Ok(())
}

fn invalidate_structured_analysis(path: &Path, state: &BridgeState) -> Result<(), &'static str> {
    state
        .analyzed_structured
        .lock()
        .map_err(|_| "ANALYSIS_STATE_UNAVAILABLE")?
        .remove(path);
    Ok(())
}

fn remember_structured_analysis(
    request: &Value,
    response: &Value,
    source_sha256: &str,
    source_size: usize,
    profile: &str,
    state: &BridgeState,
) -> Result<(), Value> {
    let error = |code, message| safe_error_version(3, code, message);
    let path = request
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный путь анализа."))?;
    let real = Path::new(path)
        .canonicalize()
        .map_err(|_| error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
    let analysis = valid_structured_analyze_response(response, source_sha256, source_size, profile)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Ответ анализа нельзя закрепить за сеансом."))?;
    let mut analyses = state
        .analyzed_structured
        .lock()
        .map_err(|_| error("ANALYSIS_STATE_UNAVAILABLE", "Состояние анализа недоступно."))?;
    if analyses.len() >= 128 && !analyses.contains_key(&real) {
        analyses.clear();
    }
    analyses.insert(real, analysis);
    Ok(())
}

fn authorize_structured_export(
    response: &Value,
    request: &Value,
    state: &BridgeState,
) -> Result<(), Value> {
    let error = |code, message| safe_error_version(3, code, message);
    let output = response
        .get("output")
        .and_then(Value::as_object)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if !exact_keys(output, &[
        "path", "sha256", "profile", "verified", "reopened", "source_sha256",
        "manifest_digest", "redacted", "kept", "residual_findings", "declared_losses",
    ]) {
        return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
    }
    let source_path = request
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный путь исходного файла."))?;
    let source_real = Path::new(source_path)
        .canonicalize()
        .map_err(|_| error("ANALYSIS_REQUIRED", "Сначала повторно проверьте выбранный файл."))?;
    let analysis = state
        .analyzed_structured
        .lock()
        .map_err(|_| error("ANALYSIS_REQUIRED", "Состояние анализа недоступно."))?
        .get(&source_real)
        .cloned()
        .ok_or_else(|| error("ANALYSIS_REQUIRED", "Экспорт не связан с анализом этого файла."))?;
    let source_sha256 = request.get("source_sha256").and_then(Value::as_str);
    let manifest_digest = request.get("manifest_digest").and_then(Value::as_str);
    let profile = request.get("profile").and_then(Value::as_str);
    if source_sha256 != Some(analysis.source_sha256.as_str())
        || manifest_digest != Some(analysis.manifest_digest.as_str())
        || profile != Some(analysis.profile.as_str())
        || !structured_with_manual(&analysis, request.as_object().unwrap())
    {
        return Err(error("ANALYSIS_REQUIRED", "Анализ изменился. Проверьте файл заново."));
    }
    let (expected_redacted, expected_kept) = request
        .get("decisions")
        .and_then(decision_counts)
        .ok_or_else(|| error("INVALID_DECISIONS", "Некорректный список решений."))?;
    let expected_loss = loss_for_profile(&analysis.profile)
        .ok_or_else(|| error("UNSUPPORTED_PROFILE", "Профиль результата не поддерживается."))?;
    if output.get("profile").and_then(Value::as_str) != Some(analysis.profile.as_str())
        || output.get("verified") != Some(&Value::Bool(true))
        || output.get("reopened") != Some(&Value::Bool(true))
        || output.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str())
        || output.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str())
        || output.get("redacted").and_then(Value::as_u64) != Some(expected_redacted)
        || output.get("kept").and_then(Value::as_u64) != Some(expected_kept)
        || output.get("residual_findings").and_then(Value::as_u64) != Some(automatic_kept(&analysis.finding_ids, request))
        || expected_kept > MAX_STRUCTURED_FINDINGS as u64
        || !string_array_equals(output.get("declared_losses"), &[expected_loss])
    {
        return Err(error("ENGINE_PROTOCOL", "Результат не прошёл проверку."));
    }
    let path = output
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный путь результата."))?;
    let digest = output
        .get("sha256")
        .and_then(Value::as_str)
        .filter(|hash| is_hex_sha256(hash))
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный хеш результата."))?;
    let real = canonical_file(Path::new(path))
        .map_err(|_| error("OUTPUT_UNAVAILABLE", "Результат недоступен."))?;
    let expected_extension = match analysis.profile.as_str() {
        "xml.infoset.v1" => "xml",
        "csv.cells.v1" => "csv",
        "json.tree.v1" => "json",
        _ => return Err(error("UNSUPPORTED_PROFILE", "Профиль результата не поддерживается.")),
    };
    if real == source_real
        || !has_extension(&real, expected_extension)
        || structured_profile_for_path(&real) != Some(analysis.profile.as_str())
        || !real.file_name().and_then(|name| name.to_str())
            .is_some_and(|name| valid_structured_output_name(name, expected_extension))
    {
        return Err(error("ENGINE_PROTOCOL", "Имя или формат результата не прошёл проверку."));
    }
    let directory = request
        .get("output_dir")
        .and_then(Value::as_str)
        .map(Path::new)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректная папка результата."))?;
    if real.parent() != Some(directory) {
        return Err(error("ENGINE_PROTOCOL", "Результат находится вне выбранной папки."));
    }
    // Keep the native folder selection stable until the reopened bytes have
    // been hashed and the one-session read grant has been installed.
    let selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| error("OUTPUT_DIR_CHANGED", "Папка результата недоступна."))?;
    if selected.as_deref() != Some(directory) {
        return Err(error("OUTPUT_DIR_CHANGED", "Папка сохранения изменилась во время экспорта."));
    }
    let canonical_directory = directory
        .canonicalize()
        .map_err(|_| error("OUTPUT_DIR_CHANGED", "Папка сохранения изменилась во время экспорта."))?;
    if canonical_directory.as_path() != directory || !canonical_directory.is_dir() {
        return Err(error("OUTPUT_DIR_CHANGED", "Папка сохранения изменилась во время экспорта."));
    }
    let expected_digest = digest.to_ascii_lowercase();
    let actual_digest = verify_output_bytes(&real)
        .map_err(|code| error(code, "Не удалось повторно открыть и проверить результат."))?;
    if actual_digest != expected_digest {
        return Err(error("OUTPUT_HASH_MISMATCH", "Хеш сохранённого результата не совпал."));
    }
    let mut outputs = state
        .verified_outputs
        .lock()
        .map_err(|_| error("ENGINE_PROTOCOL", "Список результатов недоступен."))?;
    if outputs.len() >= 128 {
        outputs.clear();
    }
    outputs.insert(real, expected_digest);
    Ok(())
}

fn authorize_export(response: &Value, request: &Value, state: &BridgeState) -> Result<(), Value> {
    let version = request.get("v").and_then(Value::as_u64).unwrap_or(1);
    let error = |code, message| safe_error_version(version, code, message);
    let output = response
        .get("output")
        .and_then(Value::as_object)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if version == 1 {
        if output.get("check").and_then(Value::as_str) != Some("passed") {
            return Err(error("ENGINE_PROTOCOL", "Результат не прошёл проверку."));
        }
    } else {
        let source_path = request.get("path").and_then(Value::as_str)
            .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный путь исходного файла."))?;
        let source_real = Path::new(source_path).canonicalize()
            .map_err(|_| error("ANALYSIS_REQUIRED", "Сначала повторно проверьте выбранный DOCX."))?;
        let analysis = state.analyzed_docx.lock()
            .map_err(|_| error("ANALYSIS_REQUIRED", "Состояние анализа недоступно."))?
            .get(&source_real)
            .cloned()
            .ok_or_else(|| error("ANALYSIS_REQUIRED", "Экспорт не связан с анализом этого DOCX."))?;
        if !analysis.export_allowed {
            return Err(error("INCOMPLETE_COVERAGE", "Некоторые части документа не проверены."));
        }
        if request.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str()) {
            return Err(error("SOURCE_CHANGED", "Исходный хеш не совпадает с анализом."));
        }
        if request.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str()) {
            return Err(error("MANIFEST_CHANGED", "Отпечаток манифеста не совпадает с анализом."));
        }
        if !decisions_with_manual(&analysis.finding_ids, request.as_object().unwrap()) {
            return Err(error("INVALID_DECISIONS", "Решения не совпадают с находками анализа."));
        }
        let (expected_redacted, expected_kept) = request
            .get("decisions")
            .and_then(decision_counts)
            .ok_or_else(|| error("INVALID_DECISIONS", "Некорректный список решений."))?;
        if !exact_keys(output, &["path", "sha256", "profile", "check", "redacted", "kept"])
            || output.get("profile").and_then(Value::as_str) != Some(DOCX_OUTPUT_PROFILE)
            || output.get("profile") != request.get("output_profile")
        {
            return Err(error("ENGINE_PROTOCOL", "Некорректный профиль результата."));
        }
        let check = output
            .get("check")
            .and_then(Value::as_object)
            .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректная проверка результата."))?;
        if !exact_keys(check, &["status", "source_sha256", "output_sha256", "output_profile", "verifier", "reopened", "part_checks", "residual_findings", "declared_losses", "failure_codes"])
            || check.get("status").and_then(Value::as_str) != Some("passed")
            || check.get("reopened") != Some(&Value::Bool(true))
            || check.get("source_sha256") != request.get("source_sha256")
            || check.get("output_sha256") != output.get("sha256")
            || check.get("output_profile") != request.get("output_profile")
            || !check.get("verifier").and_then(Value::as_str).is_some_and(|value| !value.is_empty())
            || !check.get("part_checks").and_then(Value::as_array).is_some_and(|value| !value.is_empty())
            || check.get("residual_findings").and_then(Value::as_u64) != Some(automatic_kept(&analysis.finding_ids, request))
            || !check.get("declared_losses").and_then(Value::as_array).is_some_and(|losses| {
                losses.len() == 1 && losses[0].as_str() == Some(DOCX_LOSS_POLICY)
            })
            || check.get("failure_codes").and_then(Value::as_array).is_none_or(|codes| !codes.is_empty())
            || output.get("redacted").and_then(Value::as_u64) != Some(expected_redacted)
            || output.get("kept").and_then(Value::as_u64) != Some(expected_kept)
            || !v2_part_checks_match(&analysis, check.get("part_checks"))
        {
            return Err(error("ENGINE_PROTOCOL", "Результат не прошёл проверку."));
        }
    }
    let path = output
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    let digest = output
        .get("sha256")
        .and_then(Value::as_str)
        .filter(|hash| is_hex_sha256(hash))
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    let real = canonical_txt(Path::new(path))
        .map_err(|_| error("OUTPUT_UNAVAILABLE", "Результат недоступен."))?;
    let directory = request
        .get("output_dir")
        .and_then(Value::as_str)
        .map(Path::new)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if real.parent() != Some(directory) {
        return Err(error("ENGINE_PROTOCOL", "Результат находится вне выбранной папки."));
    }
    // Keep the same lock order as select_output_dir. A folder switch during
    // export revokes the old selection instead of restoring its authority.
    let selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| error("ENGINE_PROTOCOL", "Папка результата недоступна."))?;
    if selected.as_deref() != Some(directory) {
        return Err(error("OUTPUT_DIR_CHANGED", "Папка сохранения изменилась во время экспорта."));
    }
    // Authorize the canonical destination before opening it, then keep the
    // folder selection stable while hashing the actual output bytes.
    let expected_digest = digest.to_ascii_lowercase();
    let actual_digest = verify_output_bytes(&real).map_err(|code| {
        error(code, "Не удалось повторно открыть и проверить выходной TXT.")
    })?;
    if actual_digest != expected_digest {
        return Err(error("OUTPUT_HASH_MISMATCH", "Хеш сохранённого результата не совпал."));
    }
    let mut outputs = state
        .verified_outputs
        .lock()
        .map_err(|_| error("ENGINE_PROTOCOL", "Список результатов недоступен."))?;
    // Bound session authority, without persisting output paths or file content.
    if outputs.len() >= 128 {
        outputs.clear();
    }
    outputs.insert(real, expected_digest);
    Ok(())
}

fn exact_keys(object: &Map<String, Value>, keys: &[&str]) -> bool {
    object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
}

    fn exact_keys_with_optional(
        object: &Map<String, Value>,
        required: &[&str],
        optional: &[&str],
    ) -> bool {
    required.iter().all(|key| object.contains_key(*key))
        && object
            .keys()
            .all(|key| required.contains(&key.as_str()) || optional.contains(&key.as_str()))
}

// Ranges are source-bound again by Python; the host accepts only IDs derived
// from this exact bounded schema, never arbitrary renderer replacements.
fn manual_ids(object: &Map<String, Value>) -> Option<HashSet<String>> {
    let mut ids = HashSet::new();
    let Some(value) = object.get("manual_redactions") else { return Some(ids) };
    let ranges = value.as_array()?;
    if ranges.len() > 1000 { return None; }
    let mut occupied: HashMap<&str, Vec<(u64, u64)>> = HashMap::new();
    for value in ranges {
        let range = value.as_object()?;
        if !exact_keys(range, &["surface_id", "start", "end"]) { return None; }
        let sid = range.get("surface_id")?.as_str()?;
        let start = range.get("start")?.as_u64()?;
        let end = range.get("end")?.as_u64()?;
        if sid.is_empty() || sid.len() > 128 || sid.contains('\0')
            || start >= end || end > 10 * 1024 * 1024 { return None; }
        let previous = occupied.entry(sid).or_default();
        if previous.iter().any(|&(a,b)| start < b && a < end) { return None; }
        previous.push((start,end));
        if !ids.insert(format!("manual:{sid}:{start}:{end}")) { return None; }
    }
    Some(ids)
}

fn decisions_with_manual(automatic: &HashSet<String>, object: &Map<String, Value>) -> bool {
    let Some(mut expected) = manual_ids(object) else { return false };
    if !expected.is_disjoint(automatic) { return false; }
    expected.extend(automatic.iter().cloned());
    let Some(decisions) = object.get("decisions").and_then(Value::as_array) else { return false };
    if decisions.len() != expected.len() || !structured_decision_shapes_match(object.get("decisions")) { return false; }
    decisions.iter().all(|d| d.get("id").and_then(Value::as_str).is_some_and(|id| expected.remove(id))) && expected.is_empty()
}

fn structured_with_manual(analysis: &AnalyzedStructured, object: &Map<String, Value>) -> bool {
    if !decisions_with_manual(&analysis.finding_ids, object) { return false; }
    let automatic = Value::Array(object["decisions"].as_array().unwrap().iter()
        .filter(|d| d.get("id").and_then(Value::as_str).is_some_and(|id| analysis.finding_ids.contains(id)))
        .cloned().collect());
    structured_decisions_match(analysis, Some(&automatic))
}

fn automatic_kept(automatic: &HashSet<String>, request: &Value) -> u64 {
    request.get("decisions").and_then(Value::as_array).map_or(0, |items| items.iter().filter(|d|
        d.get("action").and_then(Value::as_str) == Some("keep")
        && d.get("id").and_then(Value::as_str).is_some_and(|id| automatic.contains(id))).count() as u64)
}

#[tauri::command]
async fn confirm_binary_loss(app: AppHandle, state: State<'_, BridgeState>, source_path: String,
    source_sha256: String, manifest_digest: String, profile: String) -> Result<bool, String> {
    binary_bridge::confirm_loss(&app, &state, &source_path, &source_sha256, &manifest_digest, &profile).await
}

#[tauri::command]
fn read_verified_binary_output(path: String, state: State<'_, BridgeState>) -> Result<binary_bridge::BinaryPreview, String> {
    binary_bridge::read_verified(&path, &state)
}

/// Pixel rectangles for screenshots only (protocol v4): bounded count and size.
fn manual_areas_valid(object: &Map<String, Value>) -> bool {
    let Some(value) = object.get("manual_areas") else { return true };
    if object.get("v") != Some(&json!(4)) { return false; }
    let Some(items) = value.as_array() else { return false };
    items.len() <= 200 && items.iter().all(|item| {
        let Some(area) = item.as_object() else { return false };
        if !exact_keys(area, &["x0", "y0", "x1", "y1"]) { return false; }
        let get = |key: &str| area.get(key).and_then(Value::as_u64);
        match (get("x0"), get("y0"), get("x1"), get("y1")) {
            (Some(x0), Some(y0), Some(x1), Some(y1)) =>
                x1 <= 12_000 && y1 <= 12_000 && x1 >= x0 + 4 && y1 >= y0 + 4,
            _ => false,
        }
    })
}

fn exact_export_keys(object: &Map<String, Value>, required: &[&str]) -> bool {
    exact_keys_with_optional(object, required, &["replacement_mode", "manual_redactions", "manual_areas"])
        && manual_areas_valid(object)
        && manual_ids(object).is_some()
        && object.get("replacement_mode").map_or(true, |mode| {
            matches!(mode.as_str(), Some("mask" | "labels.v1"))
        })
}

fn nonempty_string<'a>(object: &'a Map<String, Value>, key: &str) -> Option<&'a str> {
    object.get(key).and_then(Value::as_str).filter(|value| !value.is_empty())
}

fn numbered_docx_part_path(path: &str, prefix: &str, suffix: &str) -> bool {
    path.strip_prefix(prefix)
        .and_then(|value| value.strip_suffix(suffix))
        .is_some_and(|digits| {
            !digits.is_empty()
                && digits.bytes().all(|byte| byte.is_ascii_digit())
                && digits.parse::<usize>().is_ok()
        })
}

fn safe_docx_structural_path(path: &str) -> bool {
    path.starts_with('/')
        && !path.contains('\\')
        && !path.chars().any(|character| character.is_control())
        && path.split('/').skip(1).all(|segment| !segment.is_empty() && segment != "." && segment != "..")
}

fn is_docx_text_part_path(path: &str, detected_type: &str) -> bool {
    if !safe_docx_structural_path(path) {
        return false;
    }
    match detected_type {
        "docx.body" => path == "/word/document.xml",
        "docx.header" => numbered_docx_part_path(path, "/word/header", ".xml"),
        "docx.footer" => numbered_docx_part_path(path, "/word/footer", ".xml"),
        "docx.notes" => matches!(path, "/word/footnotes.xml" | "/word/endnotes.xml"),
        "docx.comments" => path == "/word/comments.xml",
        _ => false,
    }
}

fn is_docx_declared_exclusion(detected_type: &str) -> bool {
    matches!(
        detected_type,
        "docx.properties"
            | "docx.ancillary_xml"
            | "docx.media_opaque"
            | "docx.relationships"
            | "docx.content_types"
    )
}

fn is_docx_declared_exclusion_path(path: &str, detected_type: &str) -> bool {
    if !safe_docx_structural_path(path) {
        return false;
    }
    match detected_type {
        "docx.properties" => matches!(
            path,
            "/docProps/core.xml" | "/docProps/app.xml" | "/docProps/custom.xml"
        ),
        "docx.ancillary_xml" => matches!(
            path,
            "/word/commentsExtended.xml"
                | "/word/commentsIds.xml"
                | "/word/commentsExtensible.xml"
                | "/word/styles.xml"
                | "/word/stylesWithEffects.xml"
                | "/word/settings.xml"
                | "/word/webSettings.xml"
                | "/word/fontTable.xml"
                | "/word/numbering.xml"
        ) || (path.starts_with("/word/theme/")
            && path.ends_with(".xml")
            && !path["/word/theme/".len()..].contains('/')),
        "docx.media_opaque" => {
            (path.starts_with("/word/media/") && path.len() > "/word/media/".len())
                || (path.starts_with("/docProps/thumbnail.")
                    && path.len() > "/docProps/thumbnail.".len())
        }
        "docx.relationships" => path == "/_rels/.rels"
            || (path.starts_with('/')
                && path.contains("/_rels/")
                && path.ends_with(".rels")),
        "docx.content_types" => path == "/[Content_Types].xml",
        _ => false,
    }
}

fn docx_relationship_source_path(path: &str) -> Option<&str> {
    let Some((source, suffix)) = path.rsplit_once("#relationship[") else { return None };
    let valid_index = suffix.strip_suffix(']').is_some_and(|digits| {
        !digits.is_empty()
            && digits.bytes().all(|byte| byte.is_ascii_digit())
            && digits.parse::<usize>().is_ok()
    });
    if valid_index
        && safe_docx_structural_path(source)
        && (source == "/_rels/.rels"
            || (source.starts_with("/word/") && source.ends_with(".xml")))
    {
        Some(source)
    } else {
        None
    }
}

fn is_docx_relationship_path(path: &str) -> bool {
    docx_relationship_source_path(path).is_some()
}

fn is_docx_text_node_path(path: &str, structural_paths: &HashMap<String, (String, Option<String>)>) -> bool {
    let Some((part_path, index_suffix)) = path.rsplit_once(":#w:t[") else { return false };
    let Some(index) = index_suffix.strip_suffix(']') else { return false };
    if index.is_empty() || !index.bytes().all(|byte| byte.is_ascii_digit())
        || index.parse::<usize>().is_err()
    {
        return false;
    }
    structural_paths.get(part_path)
        .is_some_and(|(kind, detected_type)| {
            kind == "zip_entry"
                && detected_type
                    .as_deref()
                    .is_some_and(|role| is_docx_text_part_path(part_path, role))
        })
}

fn canonical_manifest_digest(manifest: &Value) -> Option<String> {
    let object = manifest.as_object()?;
    let mut nodes = object.get("nodes")?.as_array()?.clone();
    nodes.sort_by(|left, right| {
        let left_path = left.get("structural_path").and_then(Value::as_str).unwrap_or("");
        let right_path = right.get("structural_path").and_then(Value::as_str).unwrap_or("");
        left_path.cmp(right_path).then_with(|| {
            left.get("ordinal").and_then(Value::as_u64).unwrap_or(0)
                .cmp(&right.get("ordinal").and_then(Value::as_u64).unwrap_or(0))
        })
    });
    let projection = json!({
        "schema": object.get("schema")?.clone(),
        "extractor": "docx.inventory-gate.v1",
        "nodes": nodes,
    });
    let serialized = serde_json::to_vec(&projection).ok()?;
    Some(format!("{:x}", Sha256::digest(serialized)))
}

fn analyzed_docx_from_response(response: &Value) -> Option<AnalyzedDocx> {
    let document = response.get("document")?.as_object()?;
    let manifest = response.get("manifest")?;
    let root_id = manifest.get("root_id")?.as_str()?;
    let nodes = manifest.get("nodes")?.as_array()?;
    let mut parts = HashMap::new();
    for value in nodes {
        let node = value.as_object()?;
        let id = node.get("id")?.as_str()?;
        if id == root_id { continue; }
        let part = ExpectedPart {
            structural_path: node.get("structural_path")?.as_str()?.to_owned(),
            kind: node.get("kind")?.as_str()?.to_owned(),
            coverage: node.get("coverage")?.as_str()?.to_owned(),
            extractor: node.get("extractor")?.as_str()?.to_owned(),
            detected_type: node.get("detected_type")?.as_str().map(str::to_owned),
        };
        if parts.insert(id.to_owned(), part).is_some() { return None; }
    }
    let mut finding_ids = HashSet::new();
    for value in response.get("findings")?.as_array()? {
        let id = value.get("id")?.as_str()?;
        if id.is_empty() || !finding_ids.insert(id.to_owned()) { return None; }
    }
    Some(AnalyzedDocx {
        source_sha256: document.get("sha256")?.as_str()?.to_owned(),
        manifest_digest: document.get("manifest_digest")?.as_str()?.to_owned(),
        export_allowed: document.get("export_allowed")?.as_bool()?,
        finding_ids,
        parts,
    })
}

fn string_array_equals(value: Option<&Value>, expected: &[&str]) -> bool {
    let Some(actual) = value.and_then(Value::as_array) else { return false };
    actual.len() == expected.len()
        && actual.iter().zip(expected).all(|(value, expected)| value.as_str() == Some(*expected))
}

fn decision_ids_match(analysis: &AnalyzedDocx, value: Option<&Value>) -> bool {
    let Some(decisions) = value.and_then(Value::as_array) else { return false };
    if decisions.len() != analysis.finding_ids.len() { return false; }
    let mut seen = HashSet::new();
    for decision in decisions {
        let Some(id) = decision.get("id").and_then(Value::as_str) else { return false };
        if !analysis.finding_ids.contains(id) || !seen.insert(id) { return false; }
    }
    seen.len() == analysis.finding_ids.len()
}

fn v2_part_checks_match(analysis: &AnalyzedDocx, value: Option<&Value>) -> bool {
    let Some(checks) = value.and_then(Value::as_array) else { return false };
    if !analysis.export_allowed || checks.len() != analysis.parts.len() { return false; }
    let mut seen = HashSet::new();
    for value in checks {
        let Some(check) = value.as_object() else { return false };
        if !exact_keys(check, &["source_surface_id", "disposition", "output_surface_ids", "checks"]) {
            return false;
        }
        let Some(id) = nonempty_string(check, "source_surface_id") else { return false };
        if !seen.insert(id.to_owned()) { return false; }
        let Some(part) = analysis.parts.get(id) else { return false };
        let (disposition, output_ids, expected_checks): (&str, &[&str], &[&str]) =
            if part.kind == "filename" && part.structural_path == "/source-filename"
                && part.coverage == "excluded_by_policy"
                && part.extractor == "generic-output-name.v1"
            {
                ("removed_by_declared_policy", &[], &["generic-output-name.v1"])
            } else if part.kind == "zip_entry"
                && part.coverage == "inspected"
                && part.detected_type.as_deref().is_some_and(|role| {
                    is_docx_text_part_path(&part.structural_path, role)
                })
            {
                ("replaced_verified", &["out-txt"], &[
                    "source-text-projection.v1",
                    "independent-text-transform.v1",
                    "reopened-output-equality.v1",
                ])
            } else if part.kind == "zip_entry"
                && part.detected_type.as_deref().is_some_and(|role| {
                    is_docx_declared_exclusion(role)
                        && is_docx_declared_exclusion_path(&part.structural_path, role)
                })
                && matches!(part.coverage.as_str(), "inspected" | "excluded_by_policy")
            {
                ("removed_by_declared_policy", &[], &[DOCX_LOSS_POLICY])
            } else if part.kind == "relationship"
                && part.coverage == "inspected"
                && is_docx_relationship_path(&part.structural_path)
            {
                ("removed_by_declared_policy", &[], &[DOCX_LOSS_POLICY])
            } else {
                return false;
            };
        if check.get("disposition").and_then(Value::as_str) != Some(disposition)
            || !string_array_equals(check.get("output_surface_ids"), output_ids)
            || !string_array_equals(check.get("checks"), expected_checks)
        {
            return false;
        }
    }
    seen.len() == analysis.parts.len()
}

fn valid_v2_analyze_response(fields: &Map<String, Value>) -> bool {
    let Some(document) = fields.get("document").and_then(Value::as_object) else {
        return false;
    };
    let Some(manifest) = fields.get("manifest").and_then(Value::as_object) else {
        return false;
    };
    if !exact_keys(document, &["sha256", "size", "profile", "coverage", "export_allowed", "block_codes", "manifest_digest"])
        || !document.get("sha256").and_then(Value::as_str).is_some_and(is_hex_sha256)
        || !document.get("manifest_digest").and_then(Value::as_str).is_some_and(is_hex_sha256)
        || !document.get("size").is_some_and(Value::is_u64)
        || !document.get("export_allowed").is_some_and(Value::is_boolean)
        || !exact_keys(manifest, &["schema", "root_id", "nodes"])
        || manifest.get("schema") != Some(&json!(1))
    {
        return false;
    }
    let Some(coverage) = document.get("coverage").and_then(Value::as_str) else { return false };
    let Some(export_allowed) = document.get("export_allowed").and_then(Value::as_bool) else { return false };
    let Some(profile) = document.get("profile").and_then(Value::as_str) else { return false };
    let Some(block_codes) = document.get("block_codes").and_then(Value::as_array) else { return false };
    let Some(root_id) = manifest.get("root_id").and_then(Value::as_str) else { return false };
    let Some(nodes) = manifest.get("nodes").and_then(Value::as_array) else { return false };
    let Some(texts) = fields.get("texts").and_then(Value::as_array) else { return false };
    let Some(spans) = fields.get("spans").and_then(Value::as_array) else { return false };
    let Some(findings) = fields.get("findings").and_then(Value::as_array) else { return false };
    let Some(uninspected) = fields.get("uninspected").and_then(Value::as_array) else { return false };
    if !matches!(coverage, "complete" | "incomplete") || root_id.is_empty() || nodes.is_empty()
        || !matches!(profile, DOCX_INVENTORY_PROFILE | DOCX_OUTPUT_PROFILE)
        || block_codes.iter().any(|code| !code.is_string())
        || canonical_manifest_digest(&Value::Object(manifest.clone()))
            .as_deref() != document.get("manifest_digest").and_then(Value::as_str)
    {
        return false;
    }
    if export_allowed && (coverage != "complete" || !block_codes.is_empty() || !uninspected.is_empty()
        || profile != DOCX_OUTPUT_PROFILE)
    {
        return false;
    }
    if !export_allowed && coverage == "complete" && profile != DOCX_OUTPUT_PROFILE {
        return false;
    }

    let mut node_ids = HashSet::new();
    let mut node_parents: HashMap<String, Option<String>> = HashMap::new();
    let mut node_paths_by_id: HashMap<String, String> = HashMap::new();
    let mut node_ids_by_path: HashMap<String, String> = HashMap::new();
    let mut structural_paths: HashMap<String, (String, Option<String>)> = HashMap::new();
    let mut link_targets = Vec::new();
    let mut export_text_surface_ids = HashSet::new();
    let mut export_body_count = 0usize;
    for value in nodes {
        let Some(node) = value.as_object() else { return false };
        if !exact_keys(node, &["id", "parent_id", "structural_path", "ordinal", "kind", "declared_type", "detected_type", "size", "sha256", "visibility", "coverage", "extractor", "block_code", "links"])
            || !node.get("ordinal").is_some_and(Value::is_u64)
            || !node.get("size").is_some_and(|v| v.is_null() || v.is_u64())
            || !node.get("sha256").is_some_and(|v| v.is_null() || v.as_str().is_some_and(is_hex_sha256))
            || !["declared_type", "detected_type", "block_code"].iter().all(|k| node.get(*k).is_some_and(|v| v.is_null() || v.is_string()))
            || !node.get("links").and_then(Value::as_array).is_some()
            || !matches!(node.get("visibility").and_then(Value::as_str), Some("visible" | "hidden" | "metadata" | "unknown"))
            || !matches!(node.get("coverage").and_then(Value::as_str), Some("inspected" | "opaque" | "unsupported" | "error" | "excluded_by_policy"))
        { return false; }
        let Some(id) = nonempty_string(node, "id") else { return false };
        let Some(path) = nonempty_string(node, "structural_path") else { return false };
        let Some(kind) = nonempty_string(node, "kind") else { return false };
        let Some(coverage) = node.get("coverage").and_then(Value::as_str) else { return false };
        let Some(extractor) = nonempty_string(node, "extractor") else { return false };
        let detected_type = node.get("detected_type").and_then(Value::as_str).map(str::to_owned);
        if !node_ids.insert(id.to_owned()) { return false; }
        node_paths_by_id.insert(id.to_owned(), path.to_owned());
        node_ids_by_path.insert(path.to_owned(), id.to_owned());
        if structural_paths.insert(path.to_owned(), (kind.to_owned(), detected_type)).is_some() { return false; }
        let detected_type = node.get("detected_type").and_then(Value::as_str);
        if kind == "zip_entry" {
            if let Some(role) = detected_type {
                if is_docx_text_part_path(path, role) {
                    if export_allowed {
                        if coverage != "inspected"
                            || node.get("visibility").and_then(Value::as_str) != Some("visible")
                            || !node.get("block_code").is_some_and(Value::is_null)
                            || extractor != "docx.inventory-gate.v1"
                            || !export_text_surface_ids.insert(id.to_owned())
                        {
                            return false;
                        }
                        if role == "docx.body" {
                            export_body_count += 1;
                        }
                    }
                } else if is_docx_declared_exclusion(role) {
                    if !is_docx_declared_exclusion_path(path, role) {
                        return false;
                    }
                    if export_allowed
                        && (!matches!(coverage, "inspected" | "excluded_by_policy")
                            || node.get("visibility").and_then(Value::as_str) != Some("metadata")
                            || !node.get("block_code").is_some_and(Value::is_null)
                            || extractor != "docx.inventory-gate.v1")
                    {
                        return false;
                    }
                } else if coverage == "excluded_by_policy" || export_allowed {
                    // No unrecognized ZIP role may be silently removed from a
                    // complete text export.
                    return false;
                }
            } else if coverage == "excluded_by_policy" || export_allowed {
                return false;
            }
        } else if coverage == "excluded_by_policy" && kind != "filename" {
            return false;
        }
        if export_allowed && kind == "relationship" {
            if docx_relationship_source_path(path).is_none()
                || coverage != "inspected"
                || !node.get("block_code").is_some_and(Value::is_null)
                || !node.get("visibility").and_then(Value::as_str).is_some_and(|v| v == "metadata")
                || extractor != "docx.inventory-gate.v1"
                || !detected_type.is_some_and(|value| !value.is_empty())
            {
                return false;
            }
        }
        if export_allowed
            && id != root_id
            && kind != "filename"
            && kind != "zip_entry"
            && kind != "relationship"
        {
            return false;
        }
        if id == root_id {
            if path != "/" || !node.get("parent_id").is_some_and(Value::is_null)
                || kind != "container" || coverage != "inspected"
            { return false; }
            node_parents.insert(id.to_owned(), None);
        } else {
            let Some(parent) = node.get("parent_id").and_then(Value::as_str) else { return false };
            if kind == "filename" {
                if id != "source-name" || path != "/source-filename" || parent != root_id { return false; }
                if coverage == "excluded_by_policy" {
                    if extractor != "generic-output-name.v1" || !node.get("block_code").is_some_and(Value::is_null) {
                        return false;
                    }
                } else if coverage != "unsupported" || extractor != "docx.inventory-gate.v1"
                    || node.get("block_code").and_then(Value::as_str) != Some("FILENAME_NOT_SCANNED")
                {
                    return false;
                }
            } else if coverage == "excluded_by_policy" && kind != "zip_entry" {
                return false;
            }
            node_parents.insert(id.to_owned(), Some(parent.to_owned()));
        }
        for link_value in node.get("links").and_then(Value::as_array).expect("checked above") {
            let Some(link) = link_value.as_object() else { return false };
            if !exact_keys(link, &["target_id", "external_target", "status"])
                || !link.get("target_id").is_some_and(|v| v.is_null() || v.as_str().is_some_and(|s| !s.is_empty()))
                || !link.get("external_target").is_some_and(|v| v.is_null() || v.as_str().is_some_and(|s| !s.is_empty()))
            { return false; }
            match link.get("status").and_then(Value::as_str) {
                Some("external") if link.get("target_id").is_some_and(Value::is_null)
                    && link.get("external_target").and_then(Value::as_str).is_some() => {},
                Some("resolved") if link.get("target_id").and_then(Value::as_str).is_some()
                    && link.get("external_target").is_some_and(Value::is_null) => {
                        link_targets.push(link.get("target_id").and_then(Value::as_str).unwrap_or_default().to_owned());
                    },
                Some("unresolved") if link.get("target_id").is_some_and(Value::is_null)
                    && link.get("external_target").is_some_and(Value::is_null) => {},
                _ => return false,
            }
        }
    }
    if !node_ids.contains(root_id) || node_parents.values().flatten().any(|parent| !node_ids.contains(parent))
        || link_targets.iter().any(|target| !node_ids.contains(target))
        || nodes.iter().filter(|value| value.get("kind").and_then(Value::as_str) == Some("filename")).count() != 1
    { return false; }
    if export_allowed {
        for value in nodes.iter().filter(|value| {
            value.get("kind").and_then(Value::as_str) == Some("relationship")
        }) {
            let Some(node) = value.as_object() else { return false };
            let Some(path) = node.get("structural_path").and_then(Value::as_str) else { return false };
            let Some(source_part) = docx_relationship_source_path(path) else { return false };
            let Some(expected_parent) = node_ids_by_path.get(source_part) else { return false };
            if node.get("parent_id").and_then(Value::as_str) != Some(expected_parent.as_str()) {
                return false;
            }
        }
    }
    let complete_nodes = nodes.iter().all(|value| {
        let Some(node) = value.as_object() else { return false };
        let id = node.get("id").and_then(Value::as_str).unwrap_or_default();
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or_default();
        let path = node.get("structural_path").and_then(Value::as_str).unwrap_or_default();
        let coverage = node.get("coverage").and_then(Value::as_str).unwrap_or_default();
        let role = node.get("detected_type").and_then(Value::as_str).unwrap_or_default();
        let extractor = node.get("extractor").and_then(Value::as_str).unwrap_or_default();
        if id == root_id {
            kind == "container" && path == "/" && coverage == "inspected"
        } else if id == "source-name" {
            path == "/source-filename"
                && kind == "filename"
                && coverage == "excluded_by_policy"
                && extractor == "generic-output-name.v1"
                && node.get("block_code").is_some_and(Value::is_null)
        } else if kind == "zip_entry" && is_docx_text_part_path(path, role) {
            coverage == "inspected"
                && node.get("visibility").and_then(Value::as_str) == Some("visible")
                && node.get("block_code").is_some_and(Value::is_null)
                && extractor == "docx.inventory-gate.v1"
        } else if kind == "zip_entry" && is_docx_declared_exclusion(role) {
            let expected_coverage = match role {
                "docx.properties" | "docx.ancillary_xml" | "docx.media_opaque" => {
                    coverage == "excluded_by_policy"
                }
                "docx.relationships" | "docx.content_types" => coverage == "inspected",
                _ => false,
            };
            is_docx_declared_exclusion_path(path, role)
                && expected_coverage
                && node.get("visibility").and_then(Value::as_str) == Some("metadata")
                && node.get("block_code").is_some_and(Value::is_null)
                && extractor == "docx.inventory-gate.v1"
        } else if kind == "relationship" {
            coverage == "inspected"
                && is_docx_relationship_path(path)
                && node.get("visibility").and_then(Value::as_str) == Some("metadata")
                && node.get("block_code").is_some_and(Value::is_null)
                && extractor == "docx.inventory-gate.v1"
        } else {
            false
        }
    });
    if export_allowed && !complete_nodes { return false; }
    if export_allowed && export_body_count != 1 { return false; }
    // Require every node to reach the declared root. This rejects self-parent
    // links and any detached cycle without relying on input order.
    for id in &node_ids {
        let mut current = id.as_str();
        let mut visited = HashSet::new();
        while current != root_id {
            if !visited.insert(current) { return false; }
            let Some(parent) = node_parents.get(current).and_then(Option::as_deref) else { return false };
            current = parent;
        }
    }

    let mut text_data: HashMap<String, (&str, String, usize)> = HashMap::new();
    let mut text_surface_ids = HashSet::new();
    let mut text_surface_paths: HashMap<String, String> = HashMap::new();
    for value in texts {
        let Some(text) = value.as_object() else { return false };
        if !exact_keys(text, &["id", "surface_id", "text"]) { return false; }
        let Some(id) = nonempty_string(text, "id") else { return false };
        let Some(surface) = nonempty_string(text, "surface_id") else { return false };
        let Some(content) = text.get("text").and_then(Value::as_str) else { return false };
        let Some(surface_path) = node_paths_by_id.get(surface) else { return false };
        if !structural_paths.get(surface_path).is_some_and(|(kind, role)| {
            kind == "zip_entry"
                && role.as_deref().is_some_and(|role| is_docx_text_part_path(surface_path, role))
        }) || text_surface_paths.insert(surface.to_owned(), surface_path.clone()).is_some()
        {
            return false;
        }
        if !node_ids.contains(surface)
            || (export_allowed
                && (!export_text_surface_ids.contains(surface) || !text_surface_ids.insert(surface.to_owned())))
            || text_data.insert(id.to_owned(), (content, surface.to_owned(), content.chars().count())).is_some()
        { return false; }
    }
    if export_allowed
        && (texts.len() != export_text_surface_ids.len() || text_surface_ids != export_text_surface_ids)
    { return false; }

    let mut span_data: HashMap<String, (String, String, usize, usize)> = HashMap::new();
    let mut span_byte_ranges: HashMap<String, (Option<usize>, Option<usize>)> = HashMap::new();
    let mut requested_boundaries: HashMap<String, Vec<(usize, String, bool)>> = HashMap::new();
    for value in spans {
        let Some(span) = value.as_object() else { return false };
        if !exact_keys(span, &["id", "surface_id", "channel", "logical_text_id", "start", "end", "source_ranges", "location", "normalization_version"])
            || !span.get("start").is_some_and(Value::is_u64) || !span.get("end").is_some_and(Value::is_u64)
        { return false; }
        let Some(id) = nonempty_string(span, "id") else { return false };
        let Some(surface) = nonempty_string(span, "surface_id") else { return false };
        let Some(logical_id) = nonempty_string(span, "logical_text_id") else { return false };
        let Some(channel) = nonempty_string(span, "channel") else { return false };
        let Some(norm) = nonempty_string(span, "normalization_version") else { return false };
        let Some((_, text_surface, text_len)) = text_data.get(logical_id) else { return false };
        let start = span.get("start").and_then(Value::as_u64).unwrap_or(u64::MAX) as usize;
        let end = span.get("end").and_then(Value::as_u64).unwrap_or(u64::MAX) as usize;
        if surface != text_surface || start >= end || end > *text_len || channel != "native_text" || norm != "identity.v1" { return false; }
        let Some(ranges) = span.get("source_ranges").and_then(Value::as_array) else { return false };
        if ranges.is_empty() { return false; }
        let Some(location) = span.get("location").and_then(Value::as_object) else { return false };
        if !exact_keys(location, &["type", "part", "node_indices"])
            || location.get("type").and_then(Value::as_str) != Some("docx_xml")
        {
            return false;
        }
        let Some(location_part) = location.get("part").and_then(Value::as_str) else { return false };
        if text_surface_paths.get(surface).map(String::as_str) != Some(location_part) {
            return false;
        }
        let Some(node_indices) = location.get("node_indices").and_then(Value::as_array) else { return false };
        if node_indices.len() != ranges.len() { return false; }
        for (range_value, node_index_value) in ranges.iter().zip(node_indices) {
            let Some(range) = range_value.as_object() else { return false };
            let Some(node_index) = node_index_value.as_u64() else { return false };
            let Ok(node_index) = usize::try_from(node_index) else { return false };
            if !exact_keys(range, &["node_path", "start", "end"])
                || !nonempty_string(range, "node_path").is_some_and(|path| {
                    let expected_path = format!("{location_part}:#w:t[{node_index}]");
                    path == expected_path.as_str() && is_docx_text_node_path(path, &structural_paths)
                })
                || !range.get("start").and_then(Value::as_u64).is_some()
                || !range.get("end").and_then(Value::as_u64).is_some_and(|e| e > range.get("start").and_then(Value::as_u64).unwrap_or(u64::MAX))
            { return false; }
        }
        let owned_id = id.to_owned();
        let owned_logical_id = logical_id.to_owned();
        if span_data.insert(owned_id.clone(), (owned_logical_id.clone(), surface.to_owned(), start, end)).is_some() { return false; }
        if span_byte_ranges.insert(owned_id.clone(), (None, None)).is_some() { return false; }
        let endpoints = requested_boundaries.entry(owned_logical_id).or_default();
        endpoints.push((start, owned_id.clone(), false));
        endpoints.push((end, owned_id, true));
    }

    // Translate only the requested code-point boundaries in one pass per
    // logical text; repeated `.chars().skip(offset)` would be quadratic for a
    // document with many findings.
    for (logical_id, (content, _, text_length)) in &text_data {
        let Some(mut endpoints) = requested_boundaries.remove(logical_id) else { continue };
        endpoints.sort_unstable_by_key(|(position, _, _)| *position);
        let mut next = 0;
        for (char_position, (byte_position, _)) in content.char_indices().enumerate() {
            while next < endpoints.len() && endpoints[next].0 == char_position {
                let (_, span_id, is_end) = &endpoints[next];
                let Some(range) = span_byte_ranges.get_mut(span_id) else { return false };
                if *is_end { range.1 = Some(byte_position); } else { range.0 = Some(byte_position); }
                next += 1;
            }
        }
        while next < endpoints.len() && endpoints[next].0 == *text_length {
            let (_, span_id, is_end) = &endpoints[next];
            let Some(range) = span_byte_ranges.get_mut(span_id) else { return false };
            if *is_end { range.1 = Some(content.len()); } else { range.0 = Some(content.len()); }
            next += 1;
        }
        if next != endpoints.len() { return false; }
    }
    if !requested_boundaries.is_empty() || span_byte_ranges.values().any(|(start, end)| start.is_none() || end.is_none()) { return false; }

    let mut finding_ids = HashSet::new();
    let mut referenced_spans = HashSet::new();
    for value in findings {
        let Some(finding) = value.as_object() else { return false };
        if !exact_keys(finding, &["id", "category", "span_ids", "confidence", "reason", "origin", "value", "context"]) { return false; }
        let Some(id) = nonempty_string(finding, "id") else { return false };
        let Some(category) = nonempty_string(finding, "category") else { return false };
        let Some(confidence) = finding.get("confidence").and_then(Value::as_str) else { return false };
        let Some(value_text) = finding.get("value").and_then(Value::as_str) else { return false };
        let Some(context) = finding.get("context").and_then(Value::as_str) else { return false };
        if !finding_ids.insert(id.to_owned())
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
            || confidence != "possible"
            || !nonempty_string(finding, "reason").is_some()
            || !nonempty_string(finding, "origin").is_some()
            || context.chars().count() > 100
        { return false; }
        let Some(ids) = finding.get("span_ids").and_then(Value::as_array) else { return false };
        if ids.len() != 1 { return false; }
        let Some(span_id) = ids[0].as_str() else { return false };
        let Some((logical_id, surface, _, _)) = span_data.get(span_id) else { return false };
        if !referenced_spans.insert(span_id.to_owned()) { return false; }
        let Some((content, text_surface, _)) = text_data.get(logical_id) else { return false };
        let Some((Some(start_byte), Some(end_byte))) = span_byte_ranges.get(span_id) else { return false };
        if surface != text_surface || content.get(*start_byte..*end_byte) != Some(value_text) { return false; }
    }
    if referenced_spans.len() != span_data.len() { return false; }

    for value in uninspected {
        let Some(entry) = value.as_object() else { return false };
        if !exact_keys(entry, &["surface_id", "code"])
            || !entry.get("surface_id").and_then(Value::as_str).is_some_and(|id| node_ids.contains(id))
            || !nonempty_string(entry, "code").is_some()
        { return false; }
    }
    true
}

fn validate_v2_request(object: &mut Map<String, Value>, state: &BridgeState) -> Result<(), Value> {
    let error = |code, message| safe_error_version(2, code, message);
    let operation = match object.get("op").and_then(Value::as_str) {
        Some("analyze") if exact_keys(object, &["v", "op", "path"]) => "analyze",
        Some("export")
            if exact_export_keys(
                object,
                &[
                    "v",
                    "op",
                    "path",
                    "source_sha256",
                    "manifest_digest",
                    "output_dir",
                    "output_profile",
                    "decisions",
                ],
            ) =>
        {
            "export"
        }
        Some("analyze" | "export") => return Err(error("INVALID_REQUEST", "Некорректные поля запроса.")),
        _ => return Err(error("INVALID_REQUEST", "Операция не поддерживается.")),
    };
    let path = object
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("INVALID_REQUEST", "Некорректный путь к файлу."))?;
    let real = selected_path(path, state)
        .map_err(|_| error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
    let source_real = real.clone();
    if !has_extension(&real, "docx") {
        return Err(error("UNSUPPORTED_PROFILE", "Эта версия запроса предназначена для DOCX."));
    }
    object.insert(
        "path".into(),
        Value::String(path_string(&real).map_err(|_| error("INVALID_REQUEST", "Некорректный путь к файлу."))?),
    );
    if operation == "export" {
        if !object.get("source_sha256").and_then(Value::as_str).is_some_and(is_hex_sha256)
            || !object.get("manifest_digest").and_then(Value::as_str).is_some_and(is_hex_sha256)
            || object.get("output_profile").and_then(Value::as_str) != Some(DOCX_OUTPUT_PROFILE)
        {
            return Err(error("INVALID_REQUEST", "Некорректный профиль экспорта или отпечаток."));
        }
        let directory = object
            .get("output_dir")
            .and_then(Value::as_str)
            .ok_or_else(|| error("INVALID_REQUEST", "Некорректная папка сохранения."))?;
        let real = selected_dir(directory, state)
            .map_err(|_| error("OUTPUT_DIR_NOT_SELECTED", "Выберите папку через диалог приложения."))?;
        object.insert(
            "output_dir".into(),
            Value::String(path_string(&real).map_err(|_| error("INVALID_REQUEST", "Некорректная папка сохранения."))?),
        );
        let decisions = object
            .get("decisions")
            .and_then(Value::as_array)
            .ok_or_else(|| error("INVALID_REQUEST", "Некорректный список решений."))?;
        let mut ids = HashSet::new();
        for decision in decisions {
            let Some(item) = decision.as_object() else {
                return Err(error("INVALID_REQUEST", "Некорректный список решений."));
            };
            let id = item.get("id").and_then(Value::as_str).unwrap_or("");
            if !exact_keys(item, &["id", "action"])
                || id.is_empty()
                || !ids.insert(id)
                || !matches!(item.get("action").and_then(Value::as_str), Some("redact" | "keep"))
            {
                return Err(error("INVALID_REQUEST", "Некорректный список решений."));
            }
        }
        let analysis = state
            .analyzed_docx
            .lock()
            .map_err(|_| error("ANALYSIS_REQUIRED", "Сначала заново проверьте выбранный DOCX."))?
            .get(&source_real)
            .cloned()
            .ok_or_else(|| error("ANALYSIS_REQUIRED", "Сначала проверьте этот DOCX в текущем сеансе."))?;
        if !analysis.export_allowed {
            return Err(error("INCOMPLETE_COVERAGE", "Некоторые части документа не проверены."));
        }
        if object.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str()) {
            return Err(error("SOURCE_CHANGED", "Исходный файл изменился после анализа."));
        }
        if object.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str()) {
            return Err(error("MANIFEST_CHANGED", "Сначала повторно проверьте состав файла."));
        }
        if !decisions_with_manual(&analysis.finding_ids, object) {
            return Err(error("INVALID_DECISIONS", "Требуются решения по всем находкам этого анализа."));
        }
        if !DOCX_EXPORT_ENABLED {
            return Err(error("UNSUPPORTED_PROFILE", "Экспорт DOCX ожидает проверки ядра."));
        }
    }
    Ok(())
}

fn structured_decision_shapes_match(value: Option<&Value>) -> bool {
    let Some(decisions) = value.and_then(Value::as_array) else { return false };
    let mut ids = HashSet::with_capacity(decisions.len());
    decisions.iter().all(|value| {
        let Some(decision) = value.as_object() else { return false };
        let Some(id) = decision.get("id").and_then(Value::as_str) else { return false };
        exact_keys(decision, &["id", "action"])
            && !id.is_empty()
            && matches!(decision.get("action").and_then(Value::as_str), Some("redact" | "keep"))
            && ids.insert(id)
    })
}

fn validate_v3_request(object: &mut Map<String, Value>, state: &BridgeState) -> Result<(), Value> {
    let error = |code, message| safe_error_version(3, code, message);
    let operation = match object.get("op").and_then(Value::as_str) {
        Some("analyze") if exact_keys(object, &["v", "op", "path"]) => "analyze",
        Some("export") if exact_export_keys(object, &[
            "v", "op", "path", "source_sha256", "profile", "manifest_digest", "output_dir", "decisions",
        ]) => "export",
        Some("analyze" | "export") => return Err(error("INVALID_REQUEST", "Некорректные поля запроса.")),
        _ => return Err(error("INVALID_REQUEST", "Операция не поддерживается.")),
    };
    let path = object
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| error("INVALID_REQUEST", "Некорректный путь к файлу."))?;
    let real = selected_path(path, state)
        .map_err(|_| error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
    let profile = structured_profile_for_path(&real)
        .ok_or_else(|| error("UNSUPPORTED_PROFILE", "Поддерживаются XML, CSV и JSON."))?;
    object.insert(
        "path".into(),
        Value::String(path_string(&real).map_err(|_| error("INVALID_REQUEST", "Некорректный путь к файлу."))?),
    );
    if operation == "export" {
        if !object.get("source_sha256").and_then(Value::as_str).is_some_and(is_hex_sha256)
            || !object.get("manifest_digest").and_then(Value::as_str).is_some_and(is_hex_sha256)
            || object.get("profile").and_then(Value::as_str) != Some(profile)
        {
            return Err(error("INVALID_REQUEST", "Некорректный профиль экспорта или отпечаток."));
        }
        if !structured_decision_shapes_match(object.get("decisions")) {
            return Err(error("INVALID_DECISIONS", "Некорректный список решений."));
        }
        let directory = object
            .get("output_dir")
            .and_then(Value::as_str)
            .ok_or_else(|| error("INVALID_REQUEST", "Некорректная папка сохранения."))?;
        let real_dir = selected_dir(directory, state)
            .map_err(|_| error("OUTPUT_DIR_NOT_SELECTED", "Выберите папку через диалог приложения."))?;
        object.insert(
            "output_dir".into(),
            Value::String(path_string(&real_dir).map_err(|_| error("INVALID_REQUEST", "Некорректная папка сохранения."))?),
        );
        let analysis = state
            .analyzed_structured
            .lock()
            .map_err(|_| error("ANALYSIS_REQUIRED", "Состояние анализа недоступно."))?
            .get(&real)
            .cloned()
            .ok_or_else(|| error("ANALYSIS_REQUIRED", "Сначала проверьте этот файл в текущем сеансе."))?;
        if object.get("source_sha256").and_then(Value::as_str) != Some(analysis.source_sha256.as_str()) {
            return Err(error("SOURCE_CHANGED", "Исходный хеш не совпадает с анализом."));
        }
        if object.get("manifest_digest").and_then(Value::as_str) != Some(analysis.manifest_digest.as_str()) {
            return Err(error("MANIFEST_CHANGED", "Отпечаток структуры не совпадает с анализом."));
        }
        if analysis.profile != profile {
            return Err(error("UNSUPPORTED_PROFILE", "Профиль не совпадает с анализом."));
        }
        if !structured_with_manual(&analysis, object) {
            return Err(error("INVALID_DECISIONS", "Требуются решения по всем находкам анализа."));
        }
    }
    Ok(())
}

fn validate_request(request: &mut Value, state: &BridgeState) -> Result<(), Value> {
    let Some(object) = request.as_object_mut() else {
        return Err(safe_error("BAD_REQUEST", "Некорректный запрос."));
    };
    if object.get("v") == Some(&json!(4)) {
        return binary_bridge::validate_request(object, state);
    }
    if object.get("v") == Some(&json!(2)) {
        return validate_v2_request(object, state);
    }
    if object.get("v") == Some(&json!(3)) {
        return validate_v3_request(object, state);
    }
    if object.get("v") != Some(&json!(1)) {
        return Err(safe_error("UNSUPPORTED_VERSION", "Версия запроса не поддерживается."));
    }
    let operation = match object.get("op").and_then(Value::as_str) {
        Some("analyze") => "analyze",
        Some("export") => "export",
        _ => return Err(safe_error("UNKNOWN_OPERATION", "Операция не поддерживается.")),
    };
    let valid_shape = match operation {
        "analyze" => exact_keys(object, &["v", "op", "path"]),
        "export" => exact_export_keys(
            object,
            &["v", "op", "path", "source_sha256", "output_dir", "decisions"],
        ),
        _ => false,
    };
    if !valid_shape {
        return Err(safe_error("BAD_REQUEST", "Некорректные поля запроса."));
    }
    let Some(path) = object.get("path").and_then(Value::as_str) else {
        return Err(safe_error("BAD_REQUEST", "Некорректный путь к файлу."));
    };
    let real = selected_path(path, state)
        .map_err(|_| safe_error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
    if !has_extension(&real, "txt") {
        return Err(safe_error("UNSUPPORTED_PROFILE", "Версия 1 поддерживает только TXT UTF-8."));
    }
    object.insert(
        "path".into(),
        Value::String(path_string(&real).map_err(|_| {
            safe_error("BAD_PATH", "Путь содержит неподдерживаемые символы.")
        })?),
    );
    if operation == "export" {
        let hash_ok = object
            .get("source_sha256")
            .and_then(Value::as_str)
            .is_some_and(|hash| hash.len() == 64 && hash.bytes().all(|byte| byte.is_ascii_hexdigit()));
        if !hash_ok {
            return Err(safe_error("BAD_REQUEST", "Некорректный отпечаток файла."));
        }
        let Some(directory) = object.get("output_dir").and_then(Value::as_str) else {
            return Err(safe_error("BAD_REQUEST", "Некорректная папка сохранения."));
        };
        let real = selected_dir(directory, state).map_err(|_| {
            safe_error("OUTPUT_DIR_NOT_SELECTED", "Выберите папку через диалог приложения.")
        })?;
        object.insert(
            "output_dir".into(),
            Value::String(path_string(&real).map_err(|_| {
                safe_error("BAD_PATH", "Путь содержит неподдерживаемые символы.")
            })?),
        );
        let Some(decisions) = object.get("decisions").and_then(Value::as_array) else {
            return Err(safe_error("BAD_REQUEST", "Некорректный список решений."));
        };
        if decisions.iter().any(|decision| {
            let Some(decision) = decision.as_object() else {
                return true;
            };
            !exact_keys(decision, &["id", "action"])
                || !decision.get("id").and_then(Value::as_str).is_some_and(|id| !id.is_empty())
                || !matches!(decision.get("action").and_then(Value::as_str), Some("redact" | "keep"))
        }) {
            return Err(safe_error("BAD_REQUEST", "Некорректный список решений."));
        }
    }
    Ok(())
}

async fn send_to_sidecar(app: &AppHandle, request: &Value) -> Result<Value, Value> {
    let version = request.get("v").and_then(Value::as_u64).unwrap_or(1);
    let error = |code, message| safe_error_version(version, code, message);
    let payload = serde_json::to_vec(request)
        .map_err(|_| error("BAD_REQUEST", "Некорректный запрос."))?;
    if payload.is_empty() || payload.len() > MAX_REQUEST_FRAME {
        return Err(error("FRAME_TOO_LARGE", "Запрос превышает допустимый размер."));
    }
    let mut frame = Vec::with_capacity(4 + payload.len());
    frame.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    frame.extend_from_slice(&payload);

    let command = app
        .shell()
        .sidecar("neitra-engine")
        .map_err(|_| error("ENGINE_UNAVAILABLE", "Ядро обработки недоступно."))?
        .set_raw_out(true);
    let (mut events, mut child) = command
        .spawn()
        .map_err(|_| error("ENGINE_UNAVAILABLE", "Ядро обработки недоступно."))?;
    if child.write(&frame).is_err() {
        let _ = child.kill();
        return Err(error("ENGINE_IO", "Не удалось передать задание ядру."));
    }
    let mut output = Vec::new();
    let mut exit_code = None;
    let deadline = Instant::now() + if version == 4 { Duration::from_secs(180) } else { ENGINE_TIMEOUT };
    loop {
        let event = match tokio::time::timeout_at(deadline, events.recv()).await {
            Ok(event) => event,
            Err(_) => {
                let _ = child.kill();
                return Err(error("ENGINE_TIMEOUT", "Превышено время обработки файла."));
            }
        };
        match event {
            Some(CommandEvent::Stdout(bytes)) => {
                if output.len().saturating_add(bytes.len()) > MAX_RESPONSE_FRAME + 4 {
                    let _ = child.kill();
                    return Err(error("ENGINE_PROTOCOL", "Ответ ядра превышает предел."));
                }
                output.extend_from_slice(&bytes);
                if output.len() >= 4 {
                    let declared = u32::from_be_bytes(output[..4].try_into().expect("four bytes")) as usize;
                    if declared == 0 || declared > MAX_RESPONSE_FRAME || output.len() > declared + 4 {
                        let _ = child.kill();
                        return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
                    }
                }
            }
            Some(CommandEvent::Stderr(_)) => {
                // Never log diagnostics: the child may include document content or paths.
            }
            Some(CommandEvent::Terminated(status)) => exit_code = status.code,
            Some(CommandEvent::Error(_)) => {
                let _ = child.kill();
                return Err(error("ENGINE_IO", "Сбой обмена с ядром."));
            }
            None => break,
            Some(_) => {}
        }
    }
    if exit_code != Some(0) || output.len() < 4 {
        return Err(error("ENGINE_IO", "Ядро не завершило обработку."));
    }
    let declared = u32::from_be_bytes(output[..4].try_into().expect("four bytes")) as usize;
    if declared == 0 || declared > MAX_RESPONSE_FRAME || declared + 4 != output.len() {
        return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
    }
    let response: Value = serde_json::from_slice(&output[4..])
        .map_err(|_| error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if response.get("v") != request.get("v") || !response.get("ok").is_some_and(Value::is_boolean) {
        return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
    }
    if version == 2 {
        let Some(fields) = response.as_object() else {
            return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
        };
        let shape_ok = match (request.get("op").and_then(Value::as_str), response.get("ok")) {
            (_, Some(Value::Bool(false))) => exact_keys(fields, &["v", "ok", "error"])
                && fields.get("error").and_then(Value::as_object).is_some_and(|e| {
                    exact_keys(e, &["code", "message"])
                        && e.get("code").and_then(Value::as_str).is_some_and(|v| !v.is_empty())
                        && e.get("message").and_then(Value::as_str).is_some()
                }),
            (Some("analyze"), Some(Value::Bool(true))) => exact_keys(fields, &["v", "ok", "document", "manifest", "texts", "spans", "findings", "uninspected"])
                && valid_v2_analyze_response(fields),
            (Some("export"), Some(Value::Bool(true))) => exact_keys(fields, &["v", "ok", "output"]),
            _ => false,
        };
        if !shape_ok {
            return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
        }
    }
    if version == 3 {
        let Some(fields) = response.as_object() else {
            return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
        };
        let shape_ok = match (request.get("op").and_then(Value::as_str), response.get("ok")) {
            (_, Some(Value::Bool(false))) => exact_keys(fields, &["v", "ok", "error"])
                && fields.get("error").and_then(Value::as_object).is_some_and(|e| {
                    exact_keys(e, &["code", "message"])
                        && e.get("code").and_then(Value::as_str).is_some_and(|v| !v.is_empty())
                        && e.get("message").and_then(Value::as_str).is_some()
                }),
            (Some("analyze"), Some(Value::Bool(true))) => exact_keys(fields, &[
                "v", "ok", "document", "preview", "findings", "surfaces", "manifest_digest",
            ]),
            (Some("export"), Some(Value::Bool(true))) => exact_keys(fields, &["v", "ok", "output"])
                && fields.get("output").and_then(Value::as_object).is_some_and(|output| {
                    exact_keys(output, &[
                        "path", "sha256", "profile", "verified", "reopened", "source_sha256",
                        "manifest_digest", "redacted", "kept", "residual_findings", "declared_losses",
                    ])
                }),
            _ => false,
        };
        if !shape_ok {
            return Err(error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
        }
    }
    Ok(response)
}

fn remember_v2_analysis(
    request: &Value,
    response: &Value,
    source_sha256: &str,
    state: &BridgeState,
) -> Result<(), Value> {
    let error = |code, message| safe_error_version(2, code, message);
    let path = request.get("path").and_then(Value::as_str)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Некорректный путь анализа."))?;
    let real = Path::new(path).canonicalize()
        .map_err(|_| error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
    let analysis = analyzed_docx_from_response(response)
        .ok_or_else(|| error("ENGINE_PROTOCOL", "Ответ анализа нельзя закрепить за сеансом."))?;
    if analysis.source_sha256 != source_sha256 {
        return Err(error("SOURCE_CHANGED", "Снимок исходного файла не совпадает с результатом анализа."));
    }
    let mut analyses = state.analyzed_docx.lock()
        .map_err(|_| error("ANALYSIS_STATE_UNAVAILABLE", "Состояние анализа недоступно."))?;
    if analyses.len() >= 128 && !analyses.contains_key(&real) {
        analyses.clear();
    }
    analyses.insert(real, analysis);
    Ok(())
}

#[tauri::command]
async fn engine_request(
    app: AppHandle,
    state: State<'_, BridgeState>,
    mut request: Value,
) -> Result<Value, String> {
    if let Err(error) = validate_request(&mut request, &state) {
        return Ok(error);
    }
    // One request at a time: the second call waits while the first is in progress.
    let _single_job = state.engine_queue.lock().await;
    // Recheck session state after entering the serialized bridge. An analyze
    // request queued ahead of this export may have replaced its registry entry.
    if let Err(error) = validate_request(&mut request, &state) {
        return Ok(error);
    }
    if request.get("v") == Some(&json!(4)) {
        return Ok(binary_bridge::process(&app, &state, &request).await);
    }
    let v2_analyze = request.get("v") == Some(&json!(2))
        && request.get("op").and_then(Value::as_str) == Some("analyze");
    let v2_export = request.get("v") == Some(&json!(2))
        && request.get("op").and_then(Value::as_str) == Some("export");
    let v3_analyze = request.get("v") == Some(&json!(3))
        && request.get("op").and_then(Value::as_str) == Some("analyze");
    let v3_export = request.get("v") == Some(&json!(3))
        && request.get("op").and_then(Value::as_str) == Some("export");
    if v2_analyze {
        if let Some(path) = request.get("path").and_then(Value::as_str) {
            if let Ok(real) = Path::new(path).canonicalize() {
                if let Err(code) = invalidate_docx_analysis(&real, &state) {
                    return Ok(safe_error_version(2, code, "Состояние анализа или согласия недоступно."));
                }
            }
        }
    }
    if v3_analyze {
        if let Some(path) = request.get("path").and_then(Value::as_str) {
            if let Ok(real) = Path::new(path).canonicalize() {
                if let Err(code) = invalidate_structured_analysis(&real, &state) {
                    return Ok(safe_error_version(3, code, "Состояние анализа недоступно."));
                }
            }
        }
    }

    let mut sidecar_request = request.clone();
    let mut host_source_sha256 = None;
    let mut host_structured_size = None;
    let mut host_structured_profile = None;
    if v2_analyze || v2_export {
        let source_text = request.get("path").and_then(Value::as_str).unwrap_or_default();
        let source_path = Path::new(source_text);
        let source_bytes = match read_docx_snapshot(source_path) {
            Ok(bytes) => bytes,
            Err("RESOURCE_LIMIT") => {
                return Ok(safe_error_version(2, "RESOURCE_LIMIT", "Файл превышает ограничение обработки."));
            }
            Err("UNSUPPORTED_PROFILE") => {
                return Ok(safe_error_version(2, "UNSUPPORTED_PROFILE", "Требуется обычный DOCX-файл."));
            }
            Err(_) => {
                return Ok(safe_error_version(2, "READ_FAILED", "Не удалось прочитать выбранный DOCX."));
            }
        };
        let source_sha256 = format!("{:x}", Sha256::digest(&source_bytes));
        if v2_export
            && request.get("source_sha256").and_then(Value::as_str) != Some(source_sha256.as_str())
        {
            return Ok(safe_error_version(2, "SOURCE_CHANGED", "Исходный файл изменился после анализа."));
        }
        if v2_export {
            let manifest_digest = request.get("manifest_digest").and_then(Value::as_str).unwrap_or_default();
            let output_dir = Path::new(request.get("output_dir").and_then(Value::as_str).unwrap_or_default());
            if consume_docx_loss_consent(
                source_path,
                &source_sha256,
                manifest_digest,
                output_dir,
                &state,
            ).is_err() {
                return Ok(safe_error_version(2, "LOSS_CONFIRMATION_REQUIRED", "Подтвердите потерю оформления в системном диалоге перед экспортом."));
            }
        }
        sidecar_request = match v2_sidecar_snapshot_request(&request, source_path, &source_bytes) {
            Ok(snapshot) => snapshot,
            Err("RESOURCE_LIMIT") => {
                return Ok(safe_error_version(2, "RESOURCE_LIMIT", "Файл превышает ограничение обработки."));
            }
            Err(_) => {
                return Ok(safe_error_version(2, "INVALID_REQUEST", "Некорректный снимок выбранного DOCX."));
            }
        };
        host_source_sha256 = Some(source_sha256);
    }
    if v3_analyze || v3_export {
        let source_text = request.get("path").and_then(Value::as_str).unwrap_or_default();
        let source_path = Path::new(source_text);
        let source_bytes = match read_structured_snapshot(source_path) {
            Ok(bytes) => bytes,
            Err("RESOURCE_LIMIT") => {
                return Ok(safe_error_version(3, "RESOURCE_LIMIT", "Файл превышает ограничение обработки 2 МиБ."));
            }
            Err("UNSUPPORTED_PROFILE") => {
                return Ok(safe_error_version(3, "UNSUPPORTED_PROFILE", "Поддерживаются XML, CSV и JSON."));
            }
            Err(_) => {
                return Ok(safe_error_version(3, "READ_FAILED", "Не удалось прочитать выбранный файл."));
            }
        };
        let source_sha256 = format!("{:x}", Sha256::digest(&source_bytes));
        let profile = structured_profile_for_path(source_path)
            .ok_or_else(|| "Некорректный профиль структурированного файла.".to_owned())?;
        if v3_export
            && request.get("source_sha256").and_then(Value::as_str) != Some(source_sha256.as_str())
        {
            return Ok(safe_error_version(3, "SOURCE_CHANGED", "Исходный файл изменился после анализа."));
        }
        sidecar_request = match structured_snapshot_request(&request, source_path, &source_bytes) {
            Ok(snapshot) => snapshot,
            Err("RESOURCE_LIMIT") => {
                return Ok(safe_error_version(3, "RESOURCE_LIMIT", "Файл превышает ограничение обработки 2 МиБ."));
            }
            Err(_) => {
                return Ok(safe_error_version(3, "INVALID_REQUEST", "Некорректный снимок выбранного файла."));
            }
        };
        host_source_sha256 = Some(source_sha256);
        host_structured_size = Some(source_bytes.len());
        host_structured_profile = Some(profile);
    }

    // DOCX is passed to Python as one bounded immutable snapshot. The sidecar
    // cannot reopen a renderer-selected path between validation and inspection.
    let response = send_to_sidecar(&app, &sidecar_request)
        .await
        .unwrap_or_else(|error| error);
    if v2_analyze && response.get("ok") == Some(&Value::Bool(true)) {
        if let Some(source_sha256) = host_source_sha256.as_deref() {
            if let Err(error) = remember_v2_analysis(&request, &response, source_sha256, &state) {
                return Ok(error);
            }
        }
    }
    if v3_analyze && response.get("ok") == Some(&Value::Bool(true)) {
        if let (Some(source_sha256), Some(source_size), Some(profile)) = (
            host_source_sha256.as_deref(), host_structured_size, host_structured_profile,
        ) {
            if let Err(error) = remember_structured_analysis(
                &request, &response, source_sha256, source_size, profile, &state,
            ) {
                return Ok(error);
            }
        }
    }
    if response.get("ok") == Some(&Value::Bool(true)) {
        if v2_export {
            if let Err(error) = authorize_export(&response, &request, &state) {
                return Ok(error);
            }
        } else if v3_export {
            if let Err(error) = authorize_structured_export(&response, &request, &state) {
                return Ok(error);
            }
        } else if request.get("op").and_then(Value::as_str) == Some("export") {
            if let Err(error) = authorize_export(&response, &request, &state) {
                return Ok(error);
            }
        }
    }
    Ok(response)
}

/// Files dropped on the window come from the operating system, not from page
/// script, so they are trusted exactly like a native file dialog choice.
fn handle_window_event(window: &tauri::Window, event: &tauri::WindowEvent) {
    let tauri::WindowEvent::DragDrop(drag) = event else { return };
    match drag {
        tauri::DragDropEvent::Enter { .. } => {
            let _ = window.emit("neitra://drag", true);
        }
        tauri::DragDropEvent::Leave => {
            let _ = window.emit("neitra://drag", false);
        }
        tauri::DragDropEvent::Drop { paths, .. } => {
            let _ = window.emit("neitra://drag", false);
            let state = window.state::<BridgeState>();
            let mut accepted: Vec<String> = Vec::new();
            let mut skipped = 0usize;
            for path in paths {
                match canonical_file(path) {
                    Ok(real) => {
                        if let (Ok(text), Ok(mut selected)) = (path_string(&real), state.selected_files.lock()) {
                            selected.insert(real);
                            accepted.push(text.to_owned());
                        } else {
                            skipped += 1;
                        }
                    }
                    Err(_) => skipped += 1,
                }
            }
            let _ = window.emit("neitra://files-dropped", json!({ "paths": accepted, "skipped": skipped }));
        }
        _ => {}
    }
}

pub fn run() {
    cleanup_paste_dirs(true);
    tauri::Builder::default()
        .on_window_event(handle_window_event)
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .manage(BridgeState::default())
        .invoke_handler(tauri::generate_handler![
            select_files,
            paste_file,
            select_output_dir,
            confirm_docx_loss,
            confirm_binary_loss,
            read_verified_binary_output,
            read_preview,
            read_verified_output,
            engine_request
        ])
        .build(tauri::generate_context!())
        .expect("Не удалось запустить Нейтру")
        .run(|_handle, event| {
            if let tauri::RunEvent::Exit = event {
                cleanup_paste_dirs(false);
            }
        });
}

#[cfg(test)]
mod tests {
    use super::{
        analyzed_docx_from_response, authorize_export, canonical_manifest_digest,
        authorize_structured_export, consume_docx_loss_consent, decision_ids_match,
        invalidate_docx_analysis, invalidate_structured_analysis, remember_structured_analysis,
        valid_v2_analyze_response, validate_request, validate_v2_request, verify_output_bytes,
        v2_part_checks_match, v2_sidecar_snapshot_request, read_docx_snapshot,
        registered_output_digest, structured_snapshot_request, validate_v3_request,
        is_docx_text_node_path, is_docx_text_part_path, is_docx_declared_exclusion_path,
        AnalyzedDocx, AnalyzedStructured,
        BridgeState, DocxLossConsent, MAX_DOCX_SOURCE_BYTES, MAX_VERIFIED_OUTPUT,
        MAX_STRUCTURED_SOURCE_BYTES, valid_structured_analyze_response,
        read_structured_snapshot,
    };
    use serde_json::{json, Map, Value};
    use sha2::{Digest, Sha256};
    use std::{
        collections::HashMap,
        fs,
        path::{Path, PathBuf},
        sync::atomic::{AtomicU64, Ordering},
        time::{SystemTime, UNIX_EPOCH},
    };

    static TEMP_SEQUENCE: AtomicU64 = AtomicU64::new(0);

    struct TestDir(PathBuf);

    impl TestDir {
        fn new() -> Self {
            let stamp = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("system clock")
                .as_nanos();
            let sequence = TEMP_SEQUENCE.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!(
                "neitra-bridge-test-{}-{stamp}-{sequence}",
                std::process::id()
            ));
            fs::create_dir(&path).expect("create test directory");
            Self(path)
        }
    }

    impl Drop for TestDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn response() -> Map<String, Value> {
        let mut value = json!({
            "document": {
                "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "size": 3,
                "profile": "docx.word-text-to-txt.v2",
                "coverage": "complete",
                "export_allowed": true,
                "block_codes": [],
                "manifest_digest": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            },
            "manifest": {
                "schema": 1,
                "root_id": "root",
                "nodes": [
                    {
                        "id": "root", "parent_id": null, "structural_path": "/", "ordinal": 0,
                        "kind": "container", "declared_type": "docx", "detected_type": "opc.docx",
                        "size": 3, "sha256": null, "visibility": "unknown", "coverage": "inspected",
                        "extractor": "docx.inventory-gate.v1", "block_code": null, "links": []
                    },
                    {
                        "id": "source-name", "parent_id": "root", "structural_path": "/source-filename", "ordinal": 0,
                        "kind": "filename", "declared_type": "text", "detected_type": "unicode_text",
                        "size": 8, "sha256": null, "visibility": "metadata", "coverage": "excluded_by_policy",
                        "extractor": "generic-output-name.v1", "block_code": null, "links": []
                    },
                    {
                        "id": "body", "parent_id": "root", "structural_path": "/word/document.xml", "ordinal": 0,
                        "kind": "zip_entry", "declared_type": null, "detected_type": "docx.body",
                        "size": 3, "sha256": null, "visibility": "visible", "coverage": "inspected",
                        "extractor": "docx.inventory-gate.v1", "block_code": null, "links": []
                    }
                ]
            },
            "texts": [{"id": "main-text", "surface_id": "body", "text": "abc"}],
            "spans": [{
                "id": "span-0", "surface_id": "body", "channel": "native_text",
                "logical_text_id": "main-text", "start": 0, "end": 3,
                "source_ranges": [{"node_path": "/word/document.xml:#w:t[0]", "start": 0, "end": 3}],
                "location": {
                    "type": "docx_xml", "part": "/word/document.xml", "node_indices": [0]
                }, "normalization_version": "identity.v1"
            }],
            "findings": [{
                "id": "finding-0", "category": "email", "span_ids": ["span-0"],
                "confidence": "possible", "reason": "email.syntax.v1", "origin": "rules.v1",
                "value": "abc", "context": "abc"
            }],
            "uninspected": []
        }).as_object().expect("object").clone();
        let manifest = Value::Object(value.get("manifest").expect("manifest")
            .as_object().expect("manifest object").clone());
        let digest = canonical_manifest_digest(&manifest).expect("manifest digest");
        value.get_mut("document").and_then(Value::as_object_mut).expect("document")
            .insert("manifest_digest".into(), Value::String(digest));
        value
    }

    fn refresh_manifest_digest(response: &mut Map<String, Value>) {
        let manifest = Value::Object(response.get("manifest").expect("manifest")
            .as_object().expect("manifest object").clone());
        let digest = canonical_manifest_digest(&manifest).expect("manifest digest");
        response.get_mut("document").and_then(Value::as_object_mut).expect("document")
            .insert("manifest_digest".into(), Value::String(digest));
    }

    fn manifest_node(id: &str, parent: &str, path: &str) -> Value {
        json!({
            "id": id, "parent_id": parent, "structural_path": path, "ordinal": 0,
            "kind": "zip_entry", "declared_type": null, "detected_type": "docx.unknown",
            "size": 1, "sha256": null, "visibility": "unknown", "coverage": "opaque",
            "extractor": "docx.inventory-gate.v1", "block_code": "UNINSPECTED", "links": []
        })
    }

    #[test]
    fn v2_accepts_consistent_analyze_envelope() {
        assert!(valid_v2_analyze_response(&response()));
    }

    #[test]
    fn rust_accepts_engine_generated_docx_analysis_fixture() {
        let value: Value = serde_json::from_str(include_str!("../tests/fixtures/word_analysis.json"))
            .expect("engine DOCX analysis fixture");
        let fields = value.as_object().expect("analysis response object");
        assert!(valid_v2_analyze_response(fields));
    }

    #[test]
    fn v2_rejects_declaring_inspected_package_graph_controls_as_losses() {
        for path in ["/[Content_Types].xml", "/_rels/.rels"] {
            let value: Value = serde_json::from_str(include_str!("../tests/fixtures/word_analysis.json"))
                .expect("engine DOCX analysis fixture");
            let mut fields = value.as_object().expect("analysis object").clone();
            let nodes = fields.get_mut("manifest").and_then(Value::as_object_mut)
                .and_then(|manifest| manifest.get_mut("nodes"))
                .and_then(Value::as_array_mut).expect("manifest nodes");
            let node = nodes.iter_mut().find(|node| {
                node.get("structural_path").and_then(Value::as_str) == Some(path)
            }).expect("graph control node");
            node["coverage"] = json!("excluded_by_policy");
            refresh_manifest_digest(&mut fields);
            assert!(!valid_v2_analyze_response(&fields), "must inspect {path} before export");
        }
    }

    #[test]
    fn rust_accepts_engine_generated_structured_analysis_fixture() {
        let value: Value = serde_json::from_str(include_str!("../tests/fixtures/structured_analysis.json"))
            .expect("engine structured analysis fixture");
        let document = value.get("document").expect("document");
        assert!(valid_structured_analyze_response(
            &value,
            document.get("sha256").and_then(Value::as_str).expect("source digest"),
            document.get("size").and_then(Value::as_u64).expect("source size") as usize,
            document.get("profile").and_then(Value::as_str).expect("profile"),
        ).is_some());
    }

    #[test]
    fn structured_analysis_registry_is_bounded_to_128_sessions() {
        let fixture: Value = serde_json::from_str(include_str!("../tests/fixtures/structured_analysis.json"))
            .expect("engine structured analysis fixture");
        let document = fixture.get("document").expect("document");
        let source_sha256 = document.get("sha256").and_then(Value::as_str).expect("source digest");
        let source_size = document.get("size").and_then(Value::as_u64).expect("source size") as usize;
        let profile = document.get("profile").and_then(Value::as_str).expect("profile");
        let dir = TestDir::new();
        let state = BridgeState::default();

        for index in 0..=128 {
            let source = dir.0.join(format!("source-{index}.json"));
            fs::write(&source, b"{}\n").expect("write source");
            let request = json!({"path":source.to_str().expect("source path")});
            remember_structured_analysis(
                &request,
                &fixture,
                source_sha256,
                source_size,
                profile,
                &state,
            )
            .expect("remember structured analysis");
            assert!(state.analyzed_structured.lock().expect("analysis registry").len() <= 128);
        }
        assert_eq!(state.analyzed_structured.lock().expect("analysis registry").len(), 1);
    }

    #[test]
    fn docx_validator_recognizes_only_known_text_and_declared_loss_roles() {
        for (path, role) in [
            ("/word/document.xml", "docx.body"),
            ("/word/header12.xml", "docx.header"),
            ("/word/footer2.xml", "docx.footer"),
            ("/word/footnotes.xml", "docx.notes"),
            ("/word/endnotes.xml", "docx.notes"),
            ("/word/comments.xml", "docx.comments"),
        ] {
            assert!(is_docx_text_part_path(path, role), "expected text role: {role} {path}");
        }
        assert!(!is_docx_text_part_path("/word/unknown.xml", "docx.body"));
        assert!(!is_docx_text_part_path("/word/document.xml", "docx.unknown"));

        for (path, role) in [
            ("/docProps/core.xml", "docx.properties"),
            ("/word/styles.xml", "docx.ancillary_xml"),
            ("/word/theme/theme1.xml", "docx.ancillary_xml"),
            ("/word/media/image1.png", "docx.media_opaque"),
            ("/word/_rels/document.xml.rels", "docx.relationships"),
            ("/[Content_Types].xml", "docx.content_types"),
        ] {
            assert!(is_docx_declared_exclusion_path(path, role), "expected declared loss: {role} {path}");
        }
        assert!(!is_docx_declared_exclusion_path("/word/../../private.xml", "docx.ancillary_xml"));
        assert!(!is_docx_declared_exclusion_path("/word/secret.xml", "docx.unknown"));

        let structural = HashMap::from([
            ("/word/header12.xml".to_owned(), ("zip_entry".to_owned(), Some("docx.header".to_owned()))),
            ("/word/unknown.xml".to_owned(), ("zip_entry".to_owned(), Some("docx.unknown".to_owned()))),
        ]);
        assert!(is_docx_text_node_path("/word/header12.xml:#w:t[4]", &structural));
        assert!(!is_docx_text_node_path("/word/unknown.xml:#w:t[4]", &structural));
    }

    #[test]
    fn v2_accepts_expanded_possible_detector_categories_but_rejects_unknown_or_certain() {
        for category in [
            "email", "phone", "inn", "snils", "person", "address", "passport",
            "birthdate", "account", "organization", "ogrn", "kpp", "document", "vehicle", "ip", "url",
        ] {
            let mut value = response();
            value.get_mut("findings").and_then(Value::as_array_mut).expect("findings")[0]["category"] = json!(category);
            assert!(valid_v2_analyze_response(&value), "category should be accepted: {category}");
        }
        let mut unknown = response();
        unknown.get_mut("findings").and_then(Value::as_array_mut).expect("findings")[0]["category"] = json!("unknown_category");
        assert!(!valid_v2_analyze_response(&unknown));
        let mut certain = response();
        certain.get_mut("findings").and_then(Value::as_array_mut).expect("findings")[0]["confidence"] = json!("certain");
        assert!(!valid_v2_analyze_response(&certain));
    }

    #[test]
    fn structured_snapshot_request_uses_only_an_immutable_named_snapshot() {
        let request = json!({"v":3,"op":"analyze","path":"source.json"});
        let snapshot = structured_snapshot_request(&request, Path::new("folder/source.json"), b"{}")
            .expect("structured snapshot");
        assert!(snapshot.get("path").is_none());
        assert_eq!(snapshot["source_name"], "source.json");
        assert_eq!(snapshot["source_bytes_b64"], "e30=");
    }

    #[test]
    fn structured_export_snapshot_preserves_replacement_mode() {
        let request = json!({
            "v":3,"op":"export","path":"source.json","replacement_mode":"mask"
        });
        let snapshot = structured_snapshot_request(&request, Path::new("folder/source.json"), b"{}")
            .expect("structured export snapshot");
        assert!(snapshot.get("path").is_none());
        assert_eq!(snapshot["replacement_mode"], "mask");
    }

    #[test]
    fn structured_host_snapshot_enforces_the_two_mib_limit() {
        let dir = TestDir::new();
        let source = dir.0.join("oversized.json");
        fs::write(&source, vec![0; MAX_STRUCTURED_SOURCE_BYTES as usize + 1])
            .expect("write oversized structured file");
        assert_eq!(read_structured_snapshot(&source), Err("RESOURCE_LIMIT"));
    }

    fn structured_test_analysis() -> AnalyzedStructured {
        AnalyzedStructured {
            source_sha256: "a".repeat(64),
            profile: "json.tree.v1".into(),
            manifest_digest: "b".repeat(64),
            finding_ids: std::collections::HashSet::from(["finding-1".to_owned()]),
            finding_values: HashMap::from([("finding-1".to_owned(), "private".to_owned())]),
        }
    }

    fn replacement_export_fixture(version: u64) -> (TestDir, BridgeState, Value) {
        let dir = TestDir::new();
        let extension = match version {
            1 => "txt",
            2 => "docx",
            3 => "json",
            _ => panic!("unsupported protocol version: {version}"),
        };
        let source = dir.0.join(format!("source.{extension}"));
        fs::write(&source, b"synthetic source").expect("write source");
        let output_dir = dir.0.join("output");
        fs::create_dir(&output_dir).expect("create output directory");
        let source_real = source.canonicalize().expect("canonical source");
        let output_real = output_dir.canonicalize().expect("canonical output directory");
        let state = BridgeState::default();
        state
            .selected_files
            .lock()
            .expect("selected files")
            .insert(source_real.clone());
        *state
            .selected_output_dir
            .lock()
            .expect("selected output directory") = Some(output_real.clone());

        let request = match version {
            1 => json!({
                "v":1,"op":"export","path":source_real.to_str().expect("source path"),
                "source_sha256":"a".repeat(64),"output_dir":output_real.to_str().expect("output path"),
                "decisions":[]
            }),
            2 => {
                let analysis = export_analysis();
                let source_sha256 = analysis.source_sha256.clone();
                let manifest_digest = analysis.manifest_digest.clone();
                state.analyzed_docx.lock().expect("analysis registry")
                    .insert(source_real.clone(), analysis);
                json!({
                    "v":2,"op":"export","path":source_real.to_str().expect("source path"),
                    "source_sha256":source_sha256,"manifest_digest":manifest_digest,
                    "output_dir":output_real.to_str().expect("output path"),
                    "output_profile":"docx.word-text-to-txt.v2",
                    "decisions":[{"id":"finding-0","action":"redact"}]
                })
            }
            3 => {
                let analysis = structured_test_analysis();
                let source_sha256 = analysis.source_sha256.clone();
                let manifest_digest = analysis.manifest_digest.clone();
                state.analyzed_structured.lock().expect("analysis registry")
                    .insert(source_real.clone(), analysis);
                json!({
                    "v":3,"op":"export","path":source_real.to_str().expect("source path"),
                    "source_sha256":source_sha256,"profile":"json.tree.v1",
                    "manifest_digest":manifest_digest,"output_dir":output_real.to_str().expect("output path"),
                    "decisions":[{"id":"finding-1","action":"redact"}]
                })
            }
            _ => unreachable!(),
        };
        (dir, state, request)
    }

    fn replacement_export_shape(version: u64) -> Value {
        match version {
            1 => json!({
                "v":1,"op":"export","path":"unselected.txt",
                "source_sha256":"a".repeat(64),"output_dir":"unselected","decisions":[]
            }),
            2 => json!({
                "v":2,"op":"export","path":"unselected.docx",
                "source_sha256":"a".repeat(64),"manifest_digest":"b".repeat(64),
                "output_dir":"unselected","output_profile":"docx.word-text-to-txt.v2","decisions":[]
            }),
            3 => json!({
                "v":3,"op":"export","path":"unselected.json",
                "source_sha256":"a".repeat(64),"profile":"json.tree.v1",
                "manifest_digest":"b".repeat(64),"output_dir":"unselected","decisions":[]
            }),
            _ => panic!("unsupported protocol version: {version}"),
        }
    }

    fn assert_invalid_replacement_request(version: u64, mut request: Value) {
        let error = validate_request(&mut request, &BridgeState::default())
            .expect_err("invalid replacement request shape must be rejected");
        let expected_code = if version == 1 { "BAD_REQUEST" } else { "INVALID_REQUEST" };
        assert_eq!(error["error"]["code"], expected_code);
    }

    #[test]
    fn exports_accept_only_optional_replacement_modes_for_v1_v2_and_v3() {
        for version in [1, 2, 3] {
            for mode in [None, Some(json!("mask")), Some(json!("labels.v1"))] {
                let (_dir, state, mut request) = replacement_export_fixture(version);
                if let Some(value) = &mode {
                    request["replacement_mode"] = value.clone();
                }
                validate_request(&mut request, &state)
                    .unwrap_or_else(|error| panic!("v{version} mode {mode:?} should pass: {error}"));
                assert_eq!(request.get("replacement_mode"), mode.as_ref());
            }
        }
    }

    #[test]
    fn replacement_mode_is_export_only_and_rejects_null_custom_and_bypass_shapes() {
        for version in [1, 2, 3] {
            let mut analyze = json!({"v":version,"op":"analyze","path":"unselected"});
            analyze["replacement_mode"] = json!("labels.v1");
            assert_invalid_replacement_request(version, analyze);

            for mode in [
                Value::Null,
                json!(7),
                json!(["labels.v1"]),
                json!({"mode":"labels.v1"}),
                json!("custom"),
            ] {
                let mut request = replacement_export_shape(version);
                request["replacement_mode"] = mode;
                assert_invalid_replacement_request(version, request);
            }

            for (key, value) in [
                ("replacement", json!("[CUSTOM]")),
                ("replacement_text", json!("custom output")),
                ("replacement_table", json!({"email":"custom output"})),
                ("replacements", json!([{"category":"email","value":"custom"}])),
            ] {
                let mut request = replacement_export_shape(version);
                request["replacement_mode"] = json!("labels.v1");
                request[key] = value;
                assert_invalid_replacement_request(version, request);
            }
        }
    }

    #[test]
    fn structured_export_request_requires_the_exact_session_analysis_and_decisions() {
        let dir = TestDir::new();
        let source = dir.0.join("source.json");
        fs::write(&source, b"{}\n").expect("write source");
        let output_dir = dir.0.join("output");
        fs::create_dir(&output_dir).expect("create output directory");
        let source_real = source.canonicalize().expect("canonical source");
        let output_real = output_dir.canonicalize().expect("canonical output directory");
        let state = BridgeState::default();
        state.selected_files.lock().expect("selected files").insert(source_real.clone());
        *state.selected_output_dir.lock().expect("selected output directory") = Some(output_real.clone());
        state.analyzed_structured.lock().expect("analysis registry")
            .insert(source_real.clone(), structured_test_analysis());

        let mut request = json!({
            "v":3,"op":"export","path":source_real.to_str().expect("source path"),
            "source_sha256":"a".repeat(64),"profile":"json.tree.v1",
            "manifest_digest":"b".repeat(64),"output_dir":output_real.to_str().expect("output path"),
            "decisions":[{"id":"finding-1","action":"redact"}]
        }).as_object().expect("request object").clone();
        assert!(validate_v3_request(&mut request, &state).is_ok());

        request.insert("manifest_digest".into(), json!("c".repeat(64)));
        let error = validate_v3_request(&mut request, &state).expect_err("stale manifest must fail");
        assert_eq!(error["error"]["code"], "MANIFEST_CHANGED");

        request.insert("manifest_digest".into(), json!("b".repeat(64)));
        request.insert("decisions".into(), json!([]));
        let error = validate_v3_request(&mut request, &state).expect_err("missing decision must fail");
        assert_eq!(error["error"]["code"], "INVALID_DECISIONS");
    }

    #[test]
    fn structured_reanalysis_clears_the_prior_session_record() {
        let dir = TestDir::new();
        let source = dir.0.join("source.json");
        fs::write(&source, b"{}\n").expect("write source");
        let source_real = source.canonicalize().expect("canonical source");
        let state = BridgeState::default();
        state.analyzed_structured.lock().expect("analysis registry")
            .insert(source_real.clone(), structured_test_analysis());
        assert!(invalidate_structured_analysis(&source_real, &state).is_ok());
        assert!(!state.analyzed_structured.lock().expect("analysis registry").contains_key(&source_real));
    }

    #[test]
    fn structured_export_authorizes_reopened_digest_and_only_that_same_extension_output() {
        let dir = TestDir::new();
        let output_dir = dir.0.canonicalize().expect("canonical output directory");
        let source = dir.0.join("source.json");
        fs::write(&source, b"{}\n").expect("write source");
        let source_real = source.canonicalize().expect("canonical source");
        let output = output_dir.join("neitra-0123456789abcdef0123456789abcdef.json");
        let bytes = b"{\"x\":\"[REDACTED]\"}\n";
        fs::write(&output, bytes).expect("write output");
        let output_real = output.canonicalize().expect("canonical output");
        let digest = format!("{:x}", Sha256::digest(bytes));
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("selected output directory") = Some(output_dir.clone());
        state.analyzed_structured.lock().expect("analysis registry")
            .insert(source_real.clone(), structured_test_analysis());

        let request = json!({
            "v":3,"op":"export","path":source_real.to_str().expect("source path"),
            "source_sha256":"a".repeat(64),"profile":"json.tree.v1",
            "manifest_digest":"b".repeat(64),"output_dir":output_dir.to_str().expect("output directory"),
            "decisions":[{"id":"finding-1","action":"redact"}]
        });
        let response = json!({"v":3,"ok":true,"output":{
            "path":output_real.to_str().expect("output path"),"sha256":digest,
            "profile":"json.tree.v1","verified":true,"reopened":true,
            "source_sha256":"a".repeat(64),"manifest_digest":"b".repeat(64),
            "redacted":1,"kept":0,"residual_findings":0,
            "declared_losses":["json-lexical-normalization.v1"]
        }});
        assert!(authorize_structured_export(&response, &request, &state).is_ok());
        assert_eq!(registered_output_digest(&output_real, &state), Ok(digest.clone()));

        let same_extension = output_dir.join("another.json");
        fs::write(&same_extension, bytes).expect("write unregistered same-extension file");
        let same_extension_real = same_extension.canonicalize().expect("canonical sibling");
        assert_eq!(registered_output_digest(&same_extension_real, &state), Err("OUTPUT_NOT_REGISTERED"));
    }

    #[test]
    fn structured_export_allows_a_verified_keep_with_remaining_candidate_count() {
        let dir = TestDir::new();
        let output_dir = dir.0.canonicalize().expect("canonical output directory");
        let source = dir.0.join("source.json");
        fs::write(&source, b"{}\n").expect("write source");
        let source_real = source.canonicalize().expect("canonical source");
        let output = output_dir.join("neitra-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.json");
        let bytes = b"{\"x\":\"private\"}\n";
        fs::write(&output, bytes).expect("write output");
        let output_real = output.canonicalize().expect("canonical output");
        let digest = format!("{:x}", Sha256::digest(bytes));
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("selected output directory") = Some(output_dir.clone());
        state.analyzed_structured.lock().expect("analysis registry")
            .insert(source_real.clone(), structured_test_analysis());
        let request = json!({
            "v":3,"op":"export","path":source_real.to_str().expect("source path"),
            "source_sha256":"a".repeat(64),"profile":"json.tree.v1",
            "manifest_digest":"b".repeat(64),"output_dir":output_dir.to_str().expect("output directory"),
            "decisions":[{"id":"finding-1","action":"keep"}]
        });
        let response = json!({"v":3,"ok":true,"output":{
            "path":output_real.to_str().expect("output path"),"sha256":digest,
            "profile":"json.tree.v1","verified":true,"reopened":true,
            "source_sha256":"a".repeat(64),"manifest_digest":"b".repeat(64),
            "redacted":0,"kept":1,"residual_findings":1,
            "declared_losses":["json-lexical-normalization.v1"]
        }});
        assert!(authorize_structured_export(&response, &request, &state).is_ok());

        let mut false_zero = response.clone();
        false_zero["output"]["residual_findings"] = json!(0);
        assert!(authorize_structured_export(&false_zero, &request, &state).is_err());

        let mut forged_counts = response;
        forged_counts["output"]["kept"] = json!(0);
        assert!(authorize_structured_export(&forged_counts, &request, &state).is_err());
    }

    #[test]
    fn v2_export_counters_must_match_keep_decisions_and_residual_findings() {
        let dir = TestDir::new();
        let output_dir = dir.0.canonicalize().expect("canonical output directory");
        let source = dir.0.join("source.docx");
        fs::write(&source, b"synthetic DOCX source").expect("write source");
        let source_real = source.canonicalize().expect("canonical source");
        let output = output_dir.join("verified.txt");
        let bytes = b"abc\n";
        fs::write(&output, bytes).expect("write output");
        let output_real = output.canonicalize().expect("canonical output");
        let digest = format!("{:x}", Sha256::digest(bytes));
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("selected output directory") = Some(output_dir.clone());
        let analysis = export_analysis();
        let source_sha256 = analysis.source_sha256.clone();
        let manifest_digest = analysis.manifest_digest.clone();
        state.analyzed_docx.lock().expect("analysis registry")
            .insert(source_real.clone(), analysis);
        let request = json!({
            "v":2,"op":"export","path":source_real.to_str().expect("source path"),
            "source_sha256":source_sha256,"manifest_digest":manifest_digest,
            "output_dir":output_dir.to_str().expect("output directory"),
            "output_profile":"docx.word-text-to-txt.v2",
            "decisions":[{"id":"finding-0","action":"keep"}]
        });
        let response = json!({"output":{
            "path":output_real.to_str().expect("output path"),"sha256":digest,
            "profile":"docx.word-text-to-txt.v2","redacted":0,"kept":1,
            "check":{
                "status":"passed","source_sha256":source_sha256,"output_sha256":digest,
                "output_profile":"docx.word-text-to-txt.v2","verifier":"synthetic.v1",
                "reopened":true,"part_checks":valid_part_checks(),"residual_findings":1,
                "declared_losses":["docx-to-plain-text.v1"],"failure_codes":[]
            }
        }});
        assert!(authorize_export(&response, &request, &state).is_ok());

        let mut false_zero = response.clone();
        false_zero["output"]["check"]["residual_findings"] = json!(0);
        assert!(authorize_export(&false_zero, &request, &state).is_err());

        let mut forged_counts = response;
        forged_counts["output"]["kept"] = json!(0);
        assert!(authorize_export(&forged_counts, &request, &state).is_err());
    }

    #[test]
    fn v2_manifest_digest_matches_python_canonical_json_golden() {
        let value = response();
        let manifest = Value::Object(value.get("manifest").expect("manifest")
            .as_object().expect("manifest object").clone());
        assert_eq!(
            canonical_manifest_digest(&manifest).as_deref(),
            Some("2731e61efc85e92d76fddcaa1e4b57746a2a1b736760bf1d4466764343b586a9")
        );
    }

    #[test]
    fn v2_rejects_export_for_incomplete_coverage() {
        let mut value = response();
        let document = value.get_mut("document").and_then(Value::as_object_mut).expect("document");
        document.insert("coverage".into(), Value::String("incomplete".into()));
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_cannot_export_unknown_or_unsafe_docx_roles() {
        let mut value = response();
        let body = value["manifest"]["nodes"].as_array_mut().expect("nodes")
            .iter_mut().find(|node| node["id"] == "body").expect("body");
        body["detected_type"] = json!("docx.unknown");
        body["coverage"] = json!("opaque");
        body["block_code"] = json!("UNINSPECTED");
        refresh_manifest_digest(&mut value);
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_manifest_digest_mismatch() {
        let mut value = response();
        value.get_mut("document").and_then(Value::as_object_mut).expect("document")
            .insert("manifest_digest".into(), Value::String("b".repeat(64)));
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_requires_filename_to_be_explicitly_excluded_by_policy() {
        let mut value = response();
        let filename = value["manifest"]["nodes"].as_array_mut().expect("nodes")
            .iter_mut().find(|node| node["id"] == "source-name").expect("filename");
        filename["coverage"] = Value::String("inspected".into());
        refresh_manifest_digest(&mut value);
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_dangling_finding_span_reference() {
        let mut value = response();
        value.get_mut("findings").and_then(Value::as_array_mut).expect("findings")[0]
            .as_object_mut().expect("finding")
            .insert("span_ids".into(), json!(["missing-span"]));
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_self_parent_manifest_node() {
        let mut value = response();
        value["manifest"]["nodes"].as_array_mut().expect("nodes")
            .push(manifest_node("self", "self", "/self"));
        refresh_manifest_digest(&mut value);
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_disconnected_parent_cycle() {
        let mut value = response();
        let nodes = value["manifest"]["nodes"].as_array_mut().expect("nodes");
        nodes.push(manifest_node("cycle-a", "cycle-b", "/cycle-a"));
        nodes.push(manifest_node("cycle-b", "cycle-a", "/cycle-b"));
        refresh_manifest_digest(&mut value);
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_duplicate_structural_path() {
        let mut value = response();
        value["manifest"]["nodes"].as_array_mut().expect("nodes")
            .push(manifest_node("duplicate-body", "root", "/word/document.xml"));
        refresh_manifest_digest(&mut value);
        assert!(!valid_v2_analyze_response(&value));
    }

    #[test]
    fn v2_rejects_source_range_for_unknown_manifest_node() {
        let mut value = response();
        value["spans"][0]["source_ranges"][0]["node_path"] =
            Value::String("/word/other.xml:#w:t[0]".into());
        assert!(!valid_v2_analyze_response(&value));
    }

    fn export_analysis() -> AnalyzedDocx {
        analyzed_docx_from_response(&Value::Object(response())).expect("analyzed DOCX")
    }

    fn valid_part_checks() -> Value {
        json!([
            {"source_surface_id":"source-name","disposition":"removed_by_declared_policy",
             "output_surface_ids":[],"checks":["generic-output-name.v1"]},
            {"source_surface_id":"body","disposition":"replaced_verified",
             "output_surface_ids":["out-txt"],"checks":["source-text-projection.v1",
             "independent-text-transform.v1","reopened-output-equality.v1"]}
        ])
    }

    #[test]
    fn v2_part_checks_must_cover_exact_analyzed_surfaces() {
        let analysis = export_analysis();
        let mut checks = valid_part_checks();
        assert!(v2_part_checks_match(&analysis, Some(&checks)));

        checks[1]["source_surface_id"] = Value::String("unknown".into());
        assert!(!v2_part_checks_match(&analysis, Some(&checks)));

        checks = valid_part_checks();
        checks[1]["source_surface_id"] = Value::String("source-name".into());
        assert!(!v2_part_checks_match(&analysis, Some(&checks)));

        checks = valid_part_checks();
        checks.as_array_mut().expect("checks").pop();
        assert!(!v2_part_checks_match(&analysis, Some(&checks)));

        checks = valid_part_checks();
        checks[1]["output_surface_ids"] = json!([]);
        assert!(!v2_part_checks_match(&analysis, Some(&checks)));
    }

    #[test]
    fn v2_decisions_must_match_the_analyzed_finding_ids() {
        let analysis = export_analysis();
        assert!(decision_ids_match(&analysis, Some(&json!([
            {"id":"finding-0","action":"redact"}
        ]))));
        assert!(!decision_ids_match(&analysis, Some(&json!([]))));
        assert!(!decision_ids_match(&analysis, Some(&json!([
            {"id":"unknown","action":"keep"}
        ]))));
    }

    fn install_docx_consent(
        state: &BridgeState,
        source_path: PathBuf,
        source_sha256: &str,
        manifest_digest: &str,
        output_dir: PathBuf,
    ) {
        state.docx_loss_consents.lock().expect("consent lock").insert(
            source_path,
            DocxLossConsent {
                source_sha256: source_sha256.to_owned(),
                manifest_digest: manifest_digest.to_owned(),
                output_dir,
            },
        );
    }

    #[test]
    fn v2_sidecar_request_contains_snapshot_bytes_without_renderer_path() {
        let request = json!({"v": 2, "op": "analyze", "path": "source.docx"});
        let internal = v2_sidecar_snapshot_request(
            &request,
            Path::new("nested/source.docx"),
            b"docx bytes",
        ).expect("valid DOCX snapshot");

        assert!(internal.get("path").is_none());
        assert_eq!(internal["source_name"], "source.docx");
        assert_eq!(internal["source_bytes_b64"], "ZG9jeCBieXRlcw==");
    }

    #[test]
    fn v2_export_snapshot_preserves_replacement_mode() {
        let request = json!({
            "v":2,"op":"export","path":"source.docx","replacement_mode":"labels.v1"
        });
        let internal = v2_sidecar_snapshot_request(
            &request,
            Path::new("nested/source.docx"),
            b"docx bytes",
        ).expect("valid DOCX export snapshot");
        assert!(internal.get("path").is_none());
        assert_eq!(internal["replacement_mode"], "labels.v1");
    }

    #[test]
    fn v2_sidecar_snapshot_rejects_non_docx_name_and_oversized_input() {
        let request = json!({"v": 2, "op": "analyze", "path": "source.docx"});
        assert_eq!(
            v2_sidecar_snapshot_request(&request, Path::new("source.txt"), b"bytes"),
            Err("INVALID_REQUEST"),
        );
        assert_eq!(
            v2_sidecar_snapshot_request(
                &request,
                Path::new("source.docx"),
                &vec![0; MAX_DOCX_SOURCE_BYTES as usize + 1],
            ),
            Err("RESOURCE_LIMIT"),
        );
    }

    #[test]
    fn rust_host_source_snapshot_enforces_docx_limit() {
        let dir = TestDir::new();
        let source = dir.0.join("oversized.docx");
        fs::write(&source, vec![0; MAX_DOCX_SOURCE_BYTES as usize + 1]).expect("write oversized DOCX");
        assert_eq!(read_docx_snapshot(&source), Err("RESOURCE_LIMIT"));
    }

    #[test]
    fn v2_renderer_request_cannot_supply_loss_policy_acceptance() {
        let mut request = json!({
            "v": 2,
            "op": "export",
            "path": "/not-used.docx",
            "source_sha256": "a".repeat(64),
            "manifest_digest": "b".repeat(64),
            "output_dir": "/not-used",
            "output_profile": "docx.simple-main-text-to-txt.v1",
            "accepted_loss_policy": "docx-to-plain-text.v1",
            "decisions": []
        }).as_object().expect("request object").clone();

        let error = validate_v2_request(&mut request, &BridgeState::default())
            .expect_err("renderer acceptance marker must not be in the request schema");
        assert_eq!(error["error"]["code"], "INVALID_REQUEST");
    }

    #[test]
    fn v2_export_rejects_missing_loss_consent() {
        let dir = TestDir::new();
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("output dir lock") = Some(dir.0.clone());
        let source = dir.0.join("source.docx");

        assert_eq!(
            consume_docx_loss_consent(&source, &"a".repeat(64), &"b".repeat(64), &dir.0, &state),
            Err("LOSS_CONFIRMATION_REQUIRED"),
        );
    }

    #[test]
    fn v2_export_rejects_and_consumes_mismatched_loss_consent() {
        let dir = TestDir::new();
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("output dir lock") = Some(dir.0.clone());
        let source = dir.0.join("source.docx");
        install_docx_consent(&state, source.clone(), &"a".repeat(64), &"b".repeat(64), dir.0.clone());

        assert_eq!(
            consume_docx_loss_consent(&source, &"c".repeat(64), &"b".repeat(64), &dir.0, &state),
            Err("LOSS_CONFIRMATION_REQUIRED"),
        );
        assert!(!state.docx_loss_consents.lock().expect("consent lock").contains_key(&source));
    }

    #[test]
    fn v2_export_loss_consent_is_one_use_and_path_bound() {
        let dir = TestDir::new();
        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("output dir lock") = Some(dir.0.clone());
        let source = dir.0.join("source.docx");
        let other_source = dir.0.join("other.docx");
        install_docx_consent(&state, source.clone(), &"a".repeat(64), &"b".repeat(64), dir.0.clone());

        assert_eq!(
            consume_docx_loss_consent(&other_source, &"a".repeat(64), &"b".repeat(64), &dir.0, &state),
            Err("LOSS_CONFIRMATION_REQUIRED"),
        );
        assert!(state.docx_loss_consents.lock().expect("consent lock").contains_key(&source));
        assert_eq!(
            consume_docx_loss_consent(&source, &"a".repeat(64), &"b".repeat(64), &dir.0, &state),
            Ok(()),
        );
        assert_eq!(
            consume_docx_loss_consent(&source, &"a".repeat(64), &"b".repeat(64), &dir.0, &state),
            Err("LOSS_CONFIRMATION_REQUIRED"),
        );
    }

    #[test]
    fn v2_reanalysis_invalidates_pending_loss_consent() {
        let dir = TestDir::new();
        let state = BridgeState::default();
        let source = dir.0.join("source.docx");
        install_docx_consent(&state, source.clone(), &"a".repeat(64), &"b".repeat(64), dir.0.clone());

        assert!(invalidate_docx_analysis(&source, &state).is_ok());
        assert!(!state.docx_loss_consents.lock().expect("consent lock").contains_key(&source));
    }

    #[test]
    fn verified_output_returns_sha256_of_reopened_bytes() {
        let dir = TestDir::new();
        let path = dir.0.join("verified.txt");
        let bytes = "Проверенный текст\n".as_bytes();
        fs::write(&path, bytes).expect("write test output");

        let expected = format!("{:x}", Sha256::digest(bytes));
        assert_eq!(verify_output_bytes(&path).expect("valid UTF-8 output"), expected);
    }

    #[test]
    fn authorize_export_rejects_digest_mismatch_without_granting_read_access() {
        let dir = TestDir::new();
        let output_dir = dir.0.canonicalize().expect("canonical test directory");
        let path = output_dir.join("mismatch.txt");
        fs::write(&path, b"actual result\n").expect("write test output");

        let state = BridgeState::default();
        *state.selected_output_dir.lock().expect("output directory lock") = Some(output_dir.clone());
        let request = json!({"v": 1, "output_dir": output_dir.to_str().expect("UTF-8 path")});
        let response = json!({"output": {
            "path": path.to_str().expect("UTF-8 path"),
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            "check": "passed"
        }});

        let error = authorize_export(&response, &request, &state).expect_err("digest mismatch must fail");
        assert_eq!(error["error"]["code"], "OUTPUT_HASH_MISMATCH");
        assert!(state.verified_outputs.lock().expect("verified outputs lock").is_empty());
    }

    #[test]
    fn verified_output_rejects_malformed_utf8() {
        let dir = TestDir::new();
        let path = dir.0.join("invalid-utf8.txt");
        fs::write(&path, [0xff, 0xfe]).expect("write malformed UTF-8");

        assert_eq!(verify_output_bytes(&path), Err("OUTPUT_NOT_UTF8"));
    }

    #[test]
    fn verified_output_rejects_forbidden_control_character() {
        let dir = TestDir::new();
        let path = dir.0.join("control.txt");
        fs::write(&path, b"before\x01after").expect("write control character");

        assert_eq!(verify_output_bytes(&path), Err("OUTPUT_TEXT_INVALID"));
    }

    #[test]
    fn verified_output_rejects_file_above_limit() {
        let dir = TestDir::new();
        let path = dir.0.join("oversized.txt");
        let file = fs::File::create(&path).expect("create oversized output");
        file.set_len(MAX_VERIFIED_OUTPUT + 1).expect("extend oversized output");

        assert_eq!(verify_output_bytes(&path), Err("OUTPUT_TOO_LARGE"));
    }
}

#[cfg(test)]
mod manual_area_tests {
    use super::*;

    fn request(areas: Value, version: u64) -> Map<String, Value> {
        json!({"v": version, "manual_areas": areas}).as_object().unwrap().clone()
    }

    #[test]
    fn areas_are_bounded_exact_and_v4_only() {
        assert!(manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 50, "y1": 40}]), 4)));
        assert!(manual_areas_valid(&json!({"v": 4}).as_object().unwrap().clone()));
        assert!(!manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 50, "y1": 40}]), 3)));
        assert!(!manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 3, "y1": 40}]), 4)));
        assert!(!manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 50}]), 4)));
        assert!(!manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 50, "y1": 40, "z": 1}]), 4)));
        assert!(!manual_areas_valid(&request(json!([{"x0": -1, "y0": 2, "x1": 50, "y1": 40}]), 4)));
        assert!(!manual_areas_valid(&request(json!([{"x0": 1, "y0": 2, "x1": 20000, "y1": 40}]), 4)));
        let many: Vec<Value> = (0..201).map(|_| json!({"x0": 1, "y0": 2, "x1": 50, "y1": 40})).collect();
        assert!(!manual_areas_valid(&request(Value::Array(many), 4)));
    }
}
