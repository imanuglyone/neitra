use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::{Read, Take},
    path::{Path, PathBuf},
    sync::Mutex,
    time::Duration,
};

use serde::Serialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, State};
use tauri_plugin_dialog::{DialogExt, FilePath};
use tauri_plugin_shell::{process::CommandEvent, ShellExt};
use tokio::{sync::Mutex as AsyncMutex, time::Instant};

const MAX_FRAME: usize = 8 * 1024 * 1024;
const MAX_PREVIEW: u64 = 1024 * 1024;
const ENGINE_TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Default)]
struct BridgeState {
    selected_files: Mutex<HashSet<PathBuf>>,
    selected_output_dir: Mutex<Option<PathBuf>>,
    verified_outputs: Mutex<HashMap<PathBuf, String>>,
    engine_queue: AsyncMutex<()>,
}

#[derive(Serialize)]
struct Preview {
    text: String,
    sha256: String,
}

fn safe_error(code: &'static str, message: &'static str) -> Value {
    json!({"v": 1, "ok": false, "error": {"code": code, "message": message}})
}

fn canonical_txt(path: &Path) -> Result<PathBuf, &'static str> {
    let real = path.canonicalize().map_err(|_| "Файл недоступен.")?;
    if !real.is_file() {
        return Err("Выберите обычный файл.");
    }
    if !real
        .extension()
        .and_then(|extension| extension.to_str())
        .is_some_and(|extension| extension.eq_ignore_ascii_case("txt"))
    {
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
    let real = canonical_txt(Path::new(path))?;
    let selected = state
        .selected_files
        .lock()
        .map_err(|_| "Список выбранных файлов недоступен.")?;
    if !selected.contains(&real) {
        return Err("Выберите этот файл через диалог приложения.");
    }
    Ok(real)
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
        .add_filter("Текст UTF-8", &["txt"])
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
        let real = canonical_txt(&path).map_err(str::to_owned)?;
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
    *selected = Some(real);
    Ok(Some(display))
}

#[tauri::command]
async fn read_preview(path: String, state: State<'_, BridgeState>) -> Result<Preview, String> {
    let real = selected_path(&path, &state).map_err(str::to_owned)?;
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

#[tauri::command]
async fn read_verified_output(
    path: String,
    state: State<'_, BridgeState>,
) -> Result<Preview, String> {
    let real = canonical_txt(Path::new(&path))
        .map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    let expected = state
        .verified_outputs
        .lock()
        .map_err(|_| "Список результатов недоступен.".to_owned())?
        .get(&real)
        .cloned()
        .ok_or_else(|| "Результат не был подтверждён в этом сеансе.".to_owned())?;
    // The digest is checked against the bytes from the opened handle; a path
    // substitution after canonicalization cannot disclose different content.
    let file = File::open(&real).map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    let mut bytes = Vec::new();
    file.take(MAX_PREVIEW + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "Результат недоступен или изменён.".to_owned())?;
    if bytes.len() as u64 > MAX_PREVIEW {
        return Err("Результат превышает предел просмотра 1 МиБ.".to_owned());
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

fn authorize_export(response: &Value, request: &Value, state: &BridgeState) -> Result<(), Value> {
    let output = response
        .get("output")
        .and_then(Value::as_object)
        .ok_or_else(|| safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if output.get("check").and_then(Value::as_str) != Some("passed") {
        return Err(safe_error("ENGINE_PROTOCOL", "Результат не прошёл проверку."));
    }
    let path = output
        .get("path")
        .and_then(Value::as_str)
        .ok_or_else(|| safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    let digest = output
        .get("sha256")
        .and_then(Value::as_str)
        .filter(|hash| hash.len() == 64 && hash.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .ok_or_else(|| safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    let real = canonical_txt(Path::new(path))
        .map_err(|_| safe_error("OUTPUT_UNAVAILABLE", "Результат недоступен."))?;
    let directory = request
        .get("output_dir")
        .and_then(Value::as_str)
        .map(Path::new)
        .ok_or_else(|| safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if real.parent() != Some(directory) {
        return Err(safe_error("ENGINE_PROTOCOL", "Результат находится вне выбранной папки."));
    }
    // Keep the same lock order as select_output_dir. A folder switch during
    // export revokes the old selection instead of restoring its authority.
    let selected = state
        .selected_output_dir
        .lock()
        .map_err(|_| safe_error("ENGINE_PROTOCOL", "Папка результата недоступна."))?;
    if selected.as_deref() != Some(directory) {
        return Err(safe_error("OUTPUT_DIR_CHANGED", "Папка сохранения изменилась во время экспорта."));
    }
    let mut outputs = state
        .verified_outputs
        .lock()
        .map_err(|_| safe_error("ENGINE_PROTOCOL", "Список результатов недоступен."))?;
    // Bound session authority, without persisting output paths or file content.
    if outputs.len() >= 128 {
        outputs.clear();
    }
    outputs.insert(real, digest.to_ascii_lowercase());
    Ok(())
}

fn exact_keys(object: &Map<String, Value>, keys: &[&str]) -> bool {
    object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
}

fn validate_request(request: &mut Value, state: &BridgeState) -> Result<(), Value> {
    let Some(object) = request.as_object_mut() else {
        return Err(safe_error("BAD_REQUEST", "Некорректный запрос."));
    };
    if object.get("v") != Some(&json!(1)) {
        return Err(safe_error("UNSUPPORTED_VERSION", "Версия запроса не поддерживается."));
    }
    let (operation, keys): (&str, &[&str]) = match object.get("op").and_then(Value::as_str) {
        Some("analyze") => ("analyze", &["v", "op", "path"]),
        Some("export") => (
            "export",
            &["v", "op", "path", "source_sha256", "output_dir", "decisions"],
        ),
        _ => return Err(safe_error("UNKNOWN_OPERATION", "Операция не поддерживается.")),
    };
    if !exact_keys(object, keys) {
        return Err(safe_error("BAD_REQUEST", "Некорректные поля запроса."));
    }
    let Some(path) = object.get("path").and_then(Value::as_str) else {
        return Err(safe_error("BAD_REQUEST", "Некорректный путь к файлу."));
    };
    let real = selected_path(path, state)
        .map_err(|_| safe_error("FILE_NOT_SELECTED", "Выберите файл через диалог приложения."))?;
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
    let payload = serde_json::to_vec(request)
        .map_err(|_| safe_error("BAD_REQUEST", "Некорректный запрос."))?;
    if payload.is_empty() || payload.len() > MAX_FRAME {
        return Err(safe_error("FRAME_TOO_LARGE", "Запрос превышает допустимый размер."));
    }
    let mut frame = Vec::with_capacity(4 + payload.len());
    frame.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    frame.extend_from_slice(&payload);

    let command = app
        .shell()
        .sidecar("neitra-engine")
        .map_err(|_| safe_error("ENGINE_UNAVAILABLE", "Ядро обработки недоступно."))?
        .set_raw_out(true);
    let (mut events, mut child) = command
        .spawn()
        .map_err(|_| safe_error("ENGINE_UNAVAILABLE", "Ядро обработки недоступно."))?;
    if child.write(&frame).is_err() {
        let _ = child.kill();
        return Err(safe_error("ENGINE_IO", "Не удалось передать задание ядру."));
    }
    let mut output = Vec::new();
    let mut exit_code = None;
    let deadline = Instant::now() + ENGINE_TIMEOUT;
    loop {
        let event = match tokio::time::timeout_at(deadline, events.recv()).await {
            Ok(event) => event,
            Err(_) => {
                let _ = child.kill();
                return Err(safe_error("ENGINE_TIMEOUT", "Превышено время обработки файла."));
            }
        };
        match event {
            Some(CommandEvent::Stdout(bytes)) => {
                if output.len().saturating_add(bytes.len()) > MAX_FRAME + 4 {
                    let _ = child.kill();
                    return Err(safe_error("ENGINE_PROTOCOL", "Ответ ядра превышает предел."));
                }
                output.extend_from_slice(&bytes);
                if output.len() >= 4 {
                    let declared = u32::from_be_bytes(output[..4].try_into().expect("four bytes")) as usize;
                    if declared == 0 || declared > MAX_FRAME || output.len() > declared + 4 {
                        let _ = child.kill();
                        return Err(safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
                    }
                }
            }
            Some(CommandEvent::Stderr(_)) => {
                // Never log diagnostics: the child may include document content or paths.
            }
            Some(CommandEvent::Terminated(status)) => exit_code = status.code,
            Some(CommandEvent::Error(_)) => {
                let _ = child.kill();
                return Err(safe_error("ENGINE_IO", "Сбой обмена с ядром."));
            }
            None => break,
            Some(_) => {}
        }
    }
    if exit_code != Some(0) || output.len() < 4 {
        return Err(safe_error("ENGINE_IO", "Ядро не завершило обработку."));
    }
    let declared = u32::from_be_bytes(output[..4].try_into().expect("four bytes")) as usize;
    if declared == 0 || declared > MAX_FRAME || declared + 4 != output.len() {
        return Err(safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
    }
    let response: Value = serde_json::from_slice(&output[4..])
        .map_err(|_| safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."))?;
    if response.get("v") != Some(&json!(1)) || !response.get("ok").is_some_and(Value::is_boolean) {
        return Err(safe_error("ENGINE_PROTOCOL", "Некорректный ответ ядра."));
    }
    Ok(response)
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
    let response = send_to_sidecar(&app, &request)
        .await
        .unwrap_or_else(|error| error);
    if request.get("op").and_then(Value::as_str) == Some("export")
        && response.get("ok") == Some(&Value::Bool(true))
    {
        if let Err(error) = authorize_export(&response, &request, &state) {
            return Ok(error);
        }
    }
    Ok(response)
}

pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .manage(BridgeState::default())
        .invoke_handler(tauri::generate_handler![
            select_files,
            select_output_dir,
            read_preview,
            read_verified_output,
            engine_request
        ])
        .run(tauri::generate_context!())
        .expect("Не удалось запустить Нейтру");
}
