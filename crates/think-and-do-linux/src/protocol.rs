//! Local-only `tad.ipc/1` NDJSON protocol codec, peer UID check, and runtime dir helpers.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, ErrorKind, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

pub const PROTOCOL_VERSION: u32 = 1;
#[allow(dead_code)]
pub const PROTOCOL_NAME: &str = "tad.ipc/1";
pub const BRAIN_MAX_LINE_BYTES: usize = 2 * 1024 * 1024;
pub const CONTROL_MAX_LINE_BYTES: usize = 64 * 1024;
pub const MAX_JPEG_BYTES: usize = 1_468_006; // int(1.4 * 1024 * 1024)
pub const MAX_OVERLAY_ITEMS: usize = 24;
pub const MAX_FRAME_DIM: u32 = 2560;
pub const MAX_PROMPT_CHARS: usize = 4000;
pub const MAX_ERROR_CHARS: usize = 300;
pub const MAX_SLEEP_MS: u64 = 10_000;
pub const MAX_TYPE_TEXT_CHARS: usize = 2000;

static MSG_SEQ: AtomicU64 = AtomicU64::new(1);

pub mod error_code {
    pub const PROTOCOL_MISMATCH: &str = "protocol_mismatch";
    pub const UNKNOWN_MESSAGE: &str = "unknown_message";
    pub const INVALID_PAYLOAD: &str = "invalid_payload";
    pub const FRAME_TOO_LARGE: &str = "frame_too_large";
    pub const UNAUTHORIZED_PEER: &str = "unauthorized_peer";
    pub const DRIVE_NOT_PERMITTED: &str = "drive_not_permitted";
    pub const MODE_READ_ONLY: &str = "mode_read_only";
    pub const INPUT_FAILED: &str = "input_failed";
    pub const WAYLAND_DISCONNECTED: &str = "wayland_disconnected";
    pub const PIPEWIRE_FAILED: &str = "pipewire_failed";
    pub const PORTAL_CANCELLED: &str = "portal_cancelled";
    pub const STOP_SHORTCUT_MISSING: &str = "stop_shortcut_missing";
    pub const STOPPED: &str = "stopped";
    pub const ENGINE_DISCONNECTED: &str = "engine_disconnected";
    pub const TIMEOUT: &str = "timeout";
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProtocolError {
    pub code: &'static str,
    pub message: String,
    pub recoverable: bool,
}

impl ProtocolError {
    pub fn new(code: &'static str, message: impl Into<String>, recoverable: bool) -> Self {
        Self {
            code,
            message: truncate_chars(&message.into(), MAX_ERROR_CHARS),
            recoverable,
        }
    }
}

impl std::fmt::Display for ProtocolError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for ProtocolError {}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Envelope {
    pub v: u32,
    pub msg: String,
    pub id: String,
    pub ts: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sid: Option<String>,
    pub body: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DisplayInfo {
    pub id: u32,
    pub origin_x: f64,
    pub origin_y: f64,
    pub logical_w: f64,
    pub logical_h: f64,
    pub scale: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ActiveWindowInfo {
    pub class: String,
    pub title: String,
    pub address: String,
    pub workspace: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ActionBatch {
    pub job_id: String,
    pub batch_id: String,
    pub frame_size: [u32; 2],
    pub steps: Vec<ActionStep>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ActionStep {
    pub step_id: String,
    pub kind: String,
    #[serde(default)]
    pub args: HashMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ControlRequest {
    pub v: u32,
    pub op: String,
    #[serde(default)]
    pub text: Option<String>,
    #[serde(default)]
    pub wait: Option<bool>,
    #[serde(default)]
    pub replace_active: Option<bool>,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub chained_from: Option<Value>,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub approval_id: Option<String>,
    #[serde(default)]
    pub allow: Option<bool>,
    #[serde(default)]
    pub reason: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ControlReply {
    pub v: u32,
    pub ok: bool,
    pub error_code: Option<String>,
    pub error: Option<String>,
    pub state: Option<Value>,
    pub notes: Vec<String>,
    pub steps_run: u32,
}

impl ControlReply {
    pub fn ok(state: Value, notes: Vec<String>, steps_run: u32) -> Self {
        Self {
            v: PROTOCOL_VERSION,
            ok: true,
            error_code: None,
            error: None,
            state: Some(state),
            notes,
            steps_run,
        }
    }

    pub fn err(code: &str, message: impl Into<String>, state: Option<Value>) -> Self {
        Self {
            v: PROTOCOL_VERSION,
            ok: false,
            error_code: Some(code.to_string()),
            error: Some(truncate_chars(&message.into(), MAX_ERROR_CHARS)),
            state,
            notes: Vec::new(),
            steps_run: 0,
        }
    }
}

#[derive(Debug, Clone)]
pub struct RuntimePaths {
    pub root: PathBuf,
    pub brain_sock: PathBuf,
    pub control_sock: PathBuf,
    pub desktop_json: PathBuf,
}

impl RuntimePaths {
    pub fn from_root(root: PathBuf) -> Self {
        Self {
            brain_sock: root.join("brain.sock"),
            control_sock: root.join("control.sock"),
            desktop_json: root.join("desktop.json"),
            root,
        }
    }
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

pub fn next_msg_id(prefix: &str) -> String {
    let seq = MSG_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("{prefix}_{seq}")
}

pub fn truncate_chars(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        return s.to_string();
    }
    if max_chars == 0 {
        return String::new();
    }
    s.chars().take(max_chars).collect()
}

pub fn build_envelope(msg: &str, sid: Option<&str>, body: Value) -> Envelope {
    Envelope {
        v: PROTOCOL_VERSION,
        msg: msg.to_string(),
        id: next_msg_id("h"),
        ts: now_ms(),
        sid: sid.map(|s| s.to_string()),
        body,
    }
}

pub fn encode_envelope(env: &Envelope, max_bytes: usize) -> Result<Vec<u8>, ProtocolError> {
    let mut line = serde_json::to_vec(env)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    line.push(b'\n');
    if line.len() > max_bytes {
        return Err(ProtocolError::new(
            error_code::FRAME_TOO_LARGE,
            format!("encoded message exceeds {max_bytes} bytes"),
            true,
        ));
    }
    Ok(line)
}

pub fn decode_envelope(raw: &[u8], max_bytes: usize) -> Result<Envelope, ProtocolError> {
    let line = validate_ndjson_bytes(raw, max_bytes)?;
    let val: Value = serde_json::from_str(line)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    let obj = val.as_object().ok_or_else(|| {
        ProtocolError::new(error_code::INVALID_PAYLOAD, "frame must be JSON object", true)
    })?;
    let ver = obj.get("v").and_then(Value::as_u64).ok_or_else(|| {
        ProtocolError::new(error_code::PROTOCOL_MISMATCH, "missing integer 'v'", false)
    })?;
    if ver != PROTOCOL_VERSION as u64 {
        return Err(ProtocolError::new(
            error_code::PROTOCOL_MISMATCH,
            format!("unsupported protocol version {ver}"),
            false,
        ));
    }
    let env: Envelope = serde_json::from_value(val)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    if env.msg.is_empty() {
        return Err(ProtocolError::new(error_code::INVALID_PAYLOAD, "empty msg", true));
    }
    if env.id.is_empty()
        || env.id.len() > 64
        || !env.id.bytes().all(|b| (0x21..=0x7E).contains(&b))
    {
        return Err(ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid id", true));
    }
    if !env.body.is_object() {
        return Err(ProtocolError::new(
            error_code::INVALID_PAYLOAD,
            "body must be JSON object",
            true,
        ));
    }
    Ok(env)
}

pub fn decode_control_request(raw: &[u8]) -> Result<ControlRequest, ProtocolError> {
    let line = validate_ndjson_bytes(raw, CONTROL_MAX_LINE_BYTES)?;
    let val: Value = serde_json::from_str(line)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    let obj = val.as_object().ok_or_else(|| {
        ProtocolError::new(error_code::INVALID_PAYLOAD, "request must be JSON object", true)
    })?;
    let ver = obj.get("v").and_then(Value::as_u64).ok_or_else(|| {
        ProtocolError::new(error_code::PROTOCOL_MISMATCH, "missing integer 'v'", false)
    })?;
    if ver != PROTOCOL_VERSION as u64 {
        return Err(ProtocolError::new(
            error_code::PROTOCOL_MISMATCH,
            format!("unsupported protocol version {ver}"),
            false,
        ));
    }
    let req: ControlRequest = serde_json::from_value(val)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    match req.op.as_str() {
        "submit" => {
            let text = req.text.as_deref().unwrap_or("").trim();
            if text.is_empty() || text.chars().count() > MAX_PROMPT_CHARS {
                return Err(ProtocolError::new(
                    error_code::INVALID_PAYLOAD,
                    "submit requires non-empty text (<= 4000 chars)",
                    true,
                ));
            }
        }
        "switch_mode" => match req.mode.as_deref() {
            Some("drive" | "guide" | "answer") => {}
            _ => {
                return Err(ProtocolError::new(
                    error_code::INVALID_PAYLOAD,
                    "invalid mode for switch_mode",
                    true,
                ))
            }
        },
        "approve" => {
            if req.approval_id.as_deref().unwrap_or("").is_empty() || req.allow.is_none() {
                return Err(ProtocolError::new(
                    error_code::INVALID_PAYLOAD,
                    "approve requires approval_id and boolean allow",
                    true,
                ));
            }
        }
        "halt" | "clear_overlay" | "status" | "shutdown" => {}
        other => {
            return Err(ProtocolError::new(
                error_code::UNKNOWN_MESSAGE,
                format!("unknown control op '{other}'"),
                true,
            ))
        }
    }
    Ok(req)
}

pub fn encode_control_reply(reply: &ControlReply) -> Result<Vec<u8>, ProtocolError> {
    let mut line = serde_json::to_vec(reply)
        .map_err(|e| ProtocolError::new(error_code::INVALID_PAYLOAD, e.to_string(), true))?;
    line.push(b'\n');
    if line.len() > CONTROL_MAX_LINE_BYTES {
        return Err(ProtocolError::new(
            error_code::FRAME_TOO_LARGE,
            "control reply exceeds 64 KiB",
            true,
        ));
    }
    Ok(line)
}

fn validate_ndjson_bytes(raw: &[u8], max_bytes: usize) -> Result<&str, ProtocolError> {
    if raw.len() > max_bytes {
        return Err(ProtocolError::new(
            error_code::FRAME_TOO_LARGE,
            format!("NDJSON line exceeds {max_bytes} bytes"),
            true,
        ));
    }
    let trimmed = raw.strip_suffix(b"\n").unwrap_or(raw);
    if trimmed.is_empty() {
        return Err(ProtocolError::new(
            error_code::INVALID_PAYLOAD,
            "empty NDJSON line",
            true,
        ));
    }
    if trimmed.contains(&b'\n') || trimmed.contains(&b'\r') {
        return Err(ProtocolError::new(
            error_code::INVALID_PAYLOAD,
            "embedded newline in NDJSON line",
            true,
        ));
    }
    std::str::from_utf8(trimmed)
        .map_err(|_| ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid UTF-8", true))
}

/// Read a single bounded NDJSON line from a buffered reader, draining oversized lines to `\n`.
pub fn read_ndjson_line<R: BufRead>(
    reader: &mut R,
    max_bytes: usize,
) -> io::Result<Result<Option<Vec<u8>>, ProtocolError>> {
    let mut out = Vec::new();
    let mut oversized = false;
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            if out.is_empty() && !oversized {
                return Ok(Ok(None));
            }
            if oversized {
                return Ok(Err(ProtocolError::new(
                    error_code::FRAME_TOO_LARGE,
                    format!("NDJSON line exceeds {max_bytes} bytes"),
                    true,
                )));
            }
            return Ok(Err(ProtocolError::new(
                error_code::INVALID_PAYLOAD,
                "truncated NDJSON line before EOF",
                true,
            )));
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if !oversized && out.len() + take <= max_bytes {
                out.extend_from_slice(&available[..take]);
                reader.consume(take);
                return Ok(Ok(Some(out)));
            }
            reader.consume(take);
            return Ok(Err(ProtocolError::new(
                error_code::FRAME_TOO_LARGE,
                format!("NDJSON line exceeds {max_bytes} bytes"),
                true,
            )));
        }
        let len = available.len();
        if !oversized {
            if out.len() + len > max_bytes {
                out.clear();
                oversized = true;
            } else {
                out.extend_from_slice(available);
            }
        }
        reader.consume(len);
    }
}

pub fn make_screen_frame_body(
    seq: u64,
    display_id: u32,
    width: u32,
    height: u32,
    logical_w: f64,
    logical_h: f64,
    captured_ms: u64,
    reason: &str,
    jpeg_bytes: &[u8],
    cursor: Option<(f64, f64)>,
) -> Result<Value, ProtocolError> {
    if width == 0 || height == 0 || width > MAX_FRAME_DIM || height > MAX_FRAME_DIM {
        return Err(ProtocolError::new(
            error_code::INVALID_PAYLOAD,
            format!("frame dimensions {width}x{height} out of 1..={MAX_FRAME_DIM}"),
            true,
        ));
    }
    if jpeg_bytes.len() > MAX_JPEG_BYTES {
        return Err(ProtocolError::new(
            error_code::FRAME_TOO_LARGE,
            format!("JPEG size {} exceeds {MAX_JPEG_BYTES}", jpeg_bytes.len()),
            true,
        ));
    }
    let cursor_val = cursor.map(|(x, y)| json!({"x": x, "y": y}));
    Ok(json!({
        "seq": seq,
        "display_id": display_id,
        "width": width,
        "height": height,
        "logical_w": logical_w,
        "logical_h": logical_h,
        "captured_ms": captured_ms,
        "reason": reason,
        "mime": "image/jpeg",
        "data_b64": base64_encode(jpeg_bytes),
        "cursor": cursor_val,
    }))
}

pub fn base64_encode(data: &[u8]) -> String {
    const TABLE: &[u8; 64] =
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[(n & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

#[cfg(test)]
pub fn base64_decode(input: &str) -> Result<Vec<u8>, ProtocolError> {
    let bytes = input.as_bytes();
    if bytes.len() % 4 != 0 {
        return Err(ProtocolError::new(
            error_code::INVALID_PAYLOAD,
            "invalid base64 length",
            true,
        ));
    }
    fn val(b: u8) -> Option<u8> {
        match b {
            b'A'..=b'Z' => Some(b - b'A'),
            b'a'..=b'z' => Some(b - b'a' + 26),
            b'0'..=b'9' => Some(b - b'0' + 52),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    }
    let mut out = Vec::with_capacity(bytes.len() / 4 * 3);
    for chunk in bytes.chunks(4) {
        let c0 = val(chunk[0]).ok_or_else(|| {
            ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid base64 char", true)
        })?;
        let c1 = val(chunk[1]).ok_or_else(|| {
            ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid base64 char", true)
        })?;
        let pad2 = chunk[2] == b'=';
        let pad3 = chunk[3] == b'=';
        if pad2 && !pad3 {
            return Err(ProtocolError::new(
                error_code::INVALID_PAYLOAD,
                "invalid base64 padding",
                true,
            ));
        }
        let c2 = if pad2 {
            0
        } else {
            val(chunk[2]).ok_or_else(|| {
                ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid base64 char", true)
            })?
        };
        let c3 = if pad3 {
            0
        } else {
            val(chunk[3]).ok_or_else(|| {
                ProtocolError::new(error_code::INVALID_PAYLOAD, "invalid base64 char", true)
            })?
        };
        out.push((c0 << 2) | (c1 >> 4));
        if !pad2 {
            out.push((c1 << 4) | (c2 >> 2));
        }
        if !pad3 {
            out.push((c2 << 6) | c3);
        }
    }
    Ok(out)
}

/// Resolve `$XDG_RUNTIME_DIR/think-and-do`, failing closed if unset (outside explicit override).
pub fn resolve_runtime_dir(explicit: Option<&Path>) -> Result<PathBuf, String> {
    if let Some(p) = explicit {
        if !p.is_absolute() {
            return Err("explicit --runtime-dir must be an absolute path".to_string());
        }
        return Ok(p.to_path_buf());
    }
    let raw = env::var("XDG_RUNTIME_DIR")
        .map_err(|_| "XDG_RUNTIME_DIR is unset; refusing to fall back to /tmp".to_string())?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("XDG_RUNTIME_DIR is empty; refusing to fall back to /tmp".to_string());
    }
    let base = Path::new(trimmed);
    if !base.is_absolute() {
        return Err("XDG_RUNTIME_DIR must be an absolute path".to_string());
    }
    Ok(base.join("think-and-do"))
}

/// Create/validate private directory (`0700`, owned by current UID, not a symlink).
pub fn ensure_private_dir(path: &Path, create_parents: bool) -> Result<(), String> {
    if !path.is_absolute() {
        return Err(format!("runtime dir must be absolute: {}", path.display()));
    }
    if let Ok(meta) = fs::symlink_metadata(path) {
        if meta.file_type().is_symlink() {
            return Err(format!("refusing symlink directory: {}", path.display()));
        }
    } else if create_parents {
        fs::create_dir_all(path).map_err(|e| format!("mkdir {}: {e}", path.display()))?;
    } else {
        fs::create_dir(path).map_err(|e| format!("mkdir {}: {e}", path.display()))?;
    }

    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)
        .map_err(|e| format!("open dir securely {}: {e}", path.display()))?;
    let meta = file.metadata().map_err(|e| e.to_string())?;
    let my_uid = unsafe { libc::geteuid() };
    if meta.uid() != my_uid {
        return Err(format!(
            "directory {} owned by uid {}, expected {my_uid}",
            path.display(),
            meta.uid()
        ));
    }
    if (meta.mode() & 0o777) != 0o700 {
        fs::set_permissions(path, fs::Permissions::from_mode(0o700))
            .map_err(|e| format!("chmod 0700 {}: {e}", path.display()))?;
    }
    Ok(())
}

/// Ensure runtime directory and `logs/` subdir exist with mode `0700`.
pub fn ensure_runtime_paths(explicit: Option<&Path>) -> Result<RuntimePaths, String> {
    let root = resolve_runtime_dir(explicit)?;
    ensure_private_dir(&root, explicit.is_some())?;
    ensure_private_dir(&root.join("logs"), false)?;
    Ok(RuntimePaths::from_root(root))
}

/// Atomically write JSON to `path` with mode `0600` (refusing symlink targets).
pub fn atomic_write_json<T: Serialize>(path: &Path, payload: &T) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "missing parent dir"))?;
    if let Ok(meta) = fs::symlink_metadata(path) {
        if meta.file_type().is_symlink() {
            return Err(io::Error::new(
                ErrorKind::PermissionDenied,
                "refusing to overwrite symlink",
            ));
        }
    }
    let bytes = serde_json::to_vec_pretty(payload)
        .map_err(|e| io::Error::new(ErrorKind::InvalidData, e))?;
    let mut full = bytes;
    full.push(b'\n');

    let seq = MSG_SEQ.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("state.json");
    let tmp = parent.join(format!(".{name}.{pid}.{seq}.tmp"));

    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&tmp)?;
    let write_res = (|| -> io::Result<()> {
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
        file.write_all(&full)?;
        file.sync_all()?;
        Ok(())
    })();
    drop(file);
    if let Err(err) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    if let Err(err) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    Ok(())
}

/// Kernel-verified `SO_PEERCRED` UID check on a connected Unix domain socket.
pub fn verify_peer_uid(stream: &UnixStream, expected_uid: Option<u32>) -> Result<u32, ProtocolError> {
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    let rc = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&mut cred as *mut libc::ucred).cast(),
            &mut len,
        )
    };
    if rc != 0 {
        return Err(ProtocolError::new(
            error_code::UNAUTHORIZED_PEER,
            format!("SO_PEERCRED failed: {}", io::Error::last_os_error()),
            false,
        ));
    }
    let expected = expected_uid.unwrap_or_else(|| unsafe { libc::geteuid() });
    if cred.uid != expected {
        return Err(ProtocolError::new(
            error_code::UNAUTHORIZED_PEER,
            format!("unauthorized peer uid {} (expected {expected})", cred.uid),
            false,
        ));
    }
    Ok(cred.uid)
}

/// Tighten permissions on a bound Unix socket path to `0600`.
pub fn chmod_0600(path: &Path) -> io::Result<()> {
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))
}

/// Check that a file exists and remove stale temp socket if needed.
pub fn remove_if_exists(path: &Path) {
    let _ = fs::remove_file(path);
}

#[allow(dead_code)]
fn _touch(_f: File) {}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn envelope_roundtrip_and_unknown_fields_ignored() {
        let env = build_envelope(
            "open_session",
            None,
            json!({
                "client_name": "think-and-do-linux/1.0",
                "mode": "guide",
                "future_extra": 123
            }),
        );
        let wire = encode_envelope(&env, BRAIN_MAX_LINE_BYTES).unwrap();
        let back = decode_envelope(&wire, BRAIN_MAX_LINE_BYTES).unwrap();
        assert_eq!(back.v, 1);
        assert_eq!(back.msg, "open_session");
        assert_eq!(back.body["mode"], "guide");
        assert_eq!(back.body["future_extra"], 123);
    }

    #[test]
    fn version_mismatch_and_oversized_rejected() {
        let bad = br#"{"v":2,"msg":"ping","id":"h_1","ts":1,"body":{}}"#;
        let err = decode_envelope(bad, BRAIN_MAX_LINE_BYTES).unwrap_err();
        assert_eq!(err.code, error_code::PROTOCOL_MISMATCH);
        assert!(!err.recoverable);

        let huge = vec![b'a'; 200];
        let err2 = decode_envelope(&huge, 64).unwrap_err();
        assert_eq!(err2.code, error_code::FRAME_TOO_LARGE);
        assert!(err2.recoverable);
    }

    #[test]
    fn read_ndjson_drains_oversized_line() {
        let mut data = vec![b'x'; 80];
        data.push(b'\n');
        data.extend_from_slice(br#"{"v":1,"msg":"pong","id":"e_1","ts":2,"body":{}}"#);
        data.push(b'\n');
        let mut cur = Cursor::new(data);
        let first = read_ndjson_line(&mut cur, 32).unwrap();
        assert_eq!(first.unwrap_err().code, error_code::FRAME_TOO_LARGE);
        let second = read_ndjson_line(&mut cur, 1024).unwrap().unwrap().unwrap();
        assert_eq!(decode_envelope(&second, 1024).unwrap().msg, "pong");
        assert!(read_ndjson_line(&mut cur, 1024).unwrap().unwrap().is_none());
    }

    #[test]
    fn base64_roundtrip() {
        for sample in [b"".as_slice(), b"a", b"ab", b"abc", b"think-and-do"] {
            let enc = base64_encode(sample);
            let dec = base64_decode(&enc).unwrap();
            assert_eq!(dec, sample);
        }
    }

    #[test]
    fn peer_cred_matches_current_uid() {
        let (a, _b) = UnixStream::pair().unwrap();
        let my_uid = unsafe { libc::geteuid() };
        assert_eq!(verify_peer_uid(&a, None).unwrap(), my_uid);
        let err = verify_peer_uid(&a, Some(my_uid + 1)).unwrap_err();
        assert_eq!(err.code, error_code::UNAUTHORIZED_PEER);
    }

    #[test]
    fn control_validation() {
        let ok = decode_control_request(br#"{"v":1,"op":"switch_mode","mode":"answer"}"#).unwrap();
        assert_eq!(ok.op, "switch_mode");
        assert_eq!(
            decode_control_request(br#"{"v":1,"op":"unknown"}"#)
                .unwrap_err()
                .code,
            error_code::UNKNOWN_MESSAGE
        );
        assert_eq!(
            decode_control_request(br#"{"v":1,"op":"submit","text":"   "}"#)
                .unwrap_err()
                .code,
            error_code::INVALID_PAYLOAD
        );
    }

    #[test]
    fn runtime_dir_rejects_symlink_and_sets_0700() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("real");
        fs::create_dir(&real).unwrap();
        fs::set_permissions(&real, fs::Permissions::from_mode(0o755)).unwrap();
        ensure_private_dir(&real, false).unwrap();
        assert_eq!(fs::metadata(&real).unwrap().mode() & 0o777, 0o700);

        let link = tmp.path().join("sym");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        assert!(ensure_private_dir(&link, false).is_err());
    }
}
