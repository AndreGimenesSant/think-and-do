//! Pure, headless-testable portal path escaping, response parsing, stream bounds,
//! and emergency-stop trigger verification rules.

use crate::hyprland::{has_global_stop_bind, has_lua_global_stop_bind};
use crate::protocol::error_code;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
static TOKEN_FILE_SEQ: AtomicU64 = AtomicU64::new(1);
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
const MAX_RESTORE_TOKEN_LEN: usize = 512;

pub const DEFAULT_APP_ID: &str = "io.thinkanddo.app";
pub const STOP_SHORTCUT_ID: &str = "think-and-do-stop";
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub const RESTORE_TOKEN_FILENAME: &str = "screencast-restore-token";
pub const PORTAL_CALL_TIMEOUT: Duration = Duration::from_secs(10);
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub const PORTAL_PICKER_TIMEOUT: Duration = Duration::from_secs(120);
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub const PIPEWIRE_FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PortalResponse {
    Success,
    Cancelled,
    Failed(u32),
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct StreamBounds {
    pub origin_x: f64,
    pub origin_y: f64,
    pub width: f64,
    pub height: f64,
}

/// Convert a D-Bus unique sender name (`:1.42`) into the portal handle segment (`1_42`).
pub fn escape_sender_for_handle(unique_name: &str) -> String {
    unique_name
        .trim_start_matches(':')
        .replace('.', "_")
        .replace('-', "_")
}

pub fn make_request_path(unique_name: &str, token: &str) -> String {
    let sender = escape_sender_for_handle(unique_name);
    format!("/org/freedesktop/portal/desktop/request/{sender}/{token}")
}

#[cfg(test)]
pub fn make_session_path(unique_name: &str, token: &str) -> String {
    let sender = escape_sender_for_handle(unique_name);
    format!("/org/freedesktop/portal/desktop/session/{sender}/{token}")
}

pub fn parse_portal_response(code: u32) -> PortalResponse {
    match code {
        0 => PortalResponse::Success,
        1 => PortalResponse::Cancelled,
        other => PortalResponse::Failed(other),
    }
}

pub fn portal_response_error(resp: PortalResponse) -> Option<(&'static str, String)> {
    match resp {
        PortalResponse::Success => None,
        PortalResponse::Cancelled => Some((
            error_code::PORTAL_CANCELLED,
            "user cancelled portal dialog".to_string(),
        )),
        PortalResponse::Failed(c) => Some((
            error_code::PIPEWIRE_FAILED,
            format!("portal request failed with code {c}"),
        )),
    }
}

/// Resolve stream bounds, falling back to PipeWire frame dimensions when portal size is missing/0x0.
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn resolve_stream_bounds(
    portal_pos: Option<(i32, i32)>,
    portal_size: Option<(i32, i32)>,
    frame_w: u32,
    frame_h: u32,
) -> StreamBounds {
    let (ox, oy) = portal_pos.unwrap_or((0, 0));
    let (w, h) = match portal_size {
        Some((pw, ph)) if pw > 0 && ph > 0 => (pw as f64, ph as f64),
        _ => (frame_w.max(1) as f64, frame_h.max(1) as f64),
    };
    StreamBounds {
        origin_x: ox as f64,
        origin_y: oy as f64,
        width: w,
        height: h,
    }
}

pub fn hyprland_bind_hint(app_id: &str, shortcut_id: &str) -> String {
    format!(
        "Add to ~/.config/hypr/bindings.lua:\n\
         hl.bind(\"SUPER + SHIFT + Escape\", hl.dsp.global(\"{app_id}:{shortcut_id}\"), \
         {{ description = \"Stop Think and Do\" }})"
    )
}

/// Fail-closed emergency-stop verification across standard portals and Hyprland.
#[cfg(test)]
pub fn verify_stop_trigger(
    trigger_description: &str,
    is_hyprland: bool,
    hyprctl_binds_output: Option<&str>,
    app_id: &str,
    shortcut_id: &str,
) -> Result<(), String> {
    verify_stop_trigger_with_lua(
        trigger_description,
        is_hyprland,
        hyprctl_binds_output,
        None,
        app_id,
        shortcut_id,
    )
}

/// Fail-closed emergency-stop verification supporting both classic Hyprland binds and Omarchy Lua binds.
pub fn verify_stop_trigger_with_lua(
    trigger_description: &str,
    is_hyprland: bool,
    hyprctl_binds_output: Option<&str>,
    bindings_lua: Option<&str>,
    app_id: &str,
    shortcut_id: &str,
) -> Result<(), String> {
    if !trigger_description.trim().is_empty() {
        return Ok(());
    }
    if is_hyprland {
        if let Some(binds) = hyprctl_binds_output {
            if has_global_stop_bind(binds, app_id, shortcut_id) {
                return Ok(());
            }
            if let Some(lua) = bindings_lua {
                if has_lua_global_stop_bind(binds, lua, app_id, shortcut_id) {
                    return Ok(());
                }
            }
        }
        return Err(format!(
            "missing Hyprland global stop shortcut {app_id}:{shortcut_id}. {}",
            hyprland_bind_hint(app_id, shortcut_id)
        ));
    }
    Err(format!(
        "portal returned empty trigger description for {shortcut_id}; refusing Drive mode"
    ))
}

/// Resolve the persistent ScreenCast restore token path (`$XDG_STATE_HOME/think-and-do/...`).
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn restore_token_path() -> Option<PathBuf> {
    if let Some(state_home) = env::var_os("XDG_STATE_HOME") {
        let p = PathBuf::from(state_home);
        if p.is_absolute() {
            return Some(p.join("think-and-do").join(RESTORE_TOKEN_FILENAME));
        }
    }
    let home = env::var_os("HOME")?;
    let p = PathBuf::from(home);
    if !p.is_absolute() {
        return None;
    }
    Some(
        p.join(".local")
            .join("state")
            .join("think-and-do")
            .join(RESTORE_TOKEN_FILENAME),
    )
}

/// Validate a portal `restore_token` before reading from disk or sending over D-Bus.
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn sanitize_restore_token(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_RESTORE_TOKEN_LEN {
        return None;
    }
    if trimmed.chars().any(|c| c.is_control()) {
        return None;
    }
    Some(trimmed.to_string())
}

/// Load a saved ScreenCast restore token, refusing symlinks and non-regular files.
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn load_restore_token_from(path: &Path) -> Option<String> {
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.file_type().is_symlink() || !meta.file_type().is_file() {
        return None;
    }
    if meta.len() > (MAX_RESTORE_TOKEN_LEN as u64) * 2 {
        return None;
    }
    let raw = fs::read_to_string(path).ok()?;
    sanitize_restore_token(&raw)
}

/// Atomically persist a ScreenCast restore token with mode `0600` (dir `0700`, no symlinks).
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn save_restore_token_to(path: &Path, token: &str) -> io::Result<()> {
    let clean = sanitize_restore_token(token)
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "invalid restore token"))?;
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "missing parent dir"))?;
    if !parent.exists() {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)?;
    }
    let pmeta = fs::symlink_metadata(parent)?;
    if pmeta.file_type().is_symlink() || !pmeta.file_type().is_dir() {
        return Err(io::Error::new(
            ErrorKind::PermissionDenied,
            "refusing non-directory state parent",
        ));
    }
    let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    if let Ok(meta) = fs::symlink_metadata(path) {
        if meta.file_type().is_symlink() {
            return Err(io::Error::new(
                ErrorKind::PermissionDenied,
                "refusing to overwrite symlink",
            ));
        }
    }

    let seq = TOKEN_FILE_SEQ.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let tmp = parent.join(format!(".{RESTORE_TOKEN_FILENAME}.{pid}.{seq}.tmp"));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&tmp)?;
    let write_res = (|| -> io::Result<()> {
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
        file.write_all(clean.as_bytes())?;
        file.write_all(b"\n")?;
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

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn remove_restore_token_at(path: &Path) {
    let _ = fs::remove_file(path);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn handle_path_escaping() {
        assert_eq!(
            make_request_path(":1.123", "tok_1"),
            "/org/freedesktop/portal/desktop/request/1_123/tok_1"
        );
        assert_eq!(
            make_session_path(":1.7.9", "sess_2"),
            "/org/freedesktop/portal/desktop/session/1_7_9/sess_2"
        );
    }

    #[test]
    fn portal_response_codes() {
        assert_eq!(parse_portal_response(0), PortalResponse::Success);
        assert_eq!(parse_portal_response(1), PortalResponse::Cancelled);
        assert_eq!(parse_portal_response(2), PortalResponse::Failed(2));
        assert_eq!(
            portal_response_error(PortalResponse::Cancelled).unwrap().0,
            error_code::PORTAL_CANCELLED
        );
    }

    #[test]
    fn stream_bounds_fallback_when_zero_or_missing() {
        let b1 = resolve_stream_bounds(Some((10, 20)), Some((1280, 832)), 2560, 1664);
        assert_eq!((b1.origin_x, b1.width, b1.height), (10.0, 1280.0, 832.0));
        let b2 = resolve_stream_bounds(None, Some((0, 0)), 2560, 1664);
        assert_eq!((b2.origin_x, b2.width, b2.height), (0.0, 2560.0, 1664.0));
        let b3 = resolve_stream_bounds(None, None, 1920, 1080);
        assert_eq!((b3.width, b3.height), (1920.0, 1080.0));
    }

    #[test]
    fn empty_trigger_rejected_unless_hyprland_bind_present() {
        assert!(verify_stop_trigger("Super+Shift+Escape", false, None, DEFAULT_APP_ID, STOP_SHORTCUT_ID).is_ok());
        assert!(verify_stop_trigger("", false, None, DEFAULT_APP_ID, STOP_SHORTCUT_ID).is_err());
        let good_binds = "bind\n\tdispatcher: global\n\targ: io.thinkanddo.app:think-and-do-stop\n";
        assert!(verify_stop_trigger("", true, Some(good_binds), DEFAULT_APP_ID, STOP_SHORTCUT_ID).is_ok());
        let bad_binds = "bind\n\tdispatcher: global\n\targ: other.app:stop\n";
        assert!(verify_stop_trigger("", true, Some(bad_binds), DEFAULT_APP_ID, STOP_SHORTCUT_ID).is_err());
        let lua_binds = "bind\n\tkey: Escape\n\tdescription: Stop Think and Do\n\tdispatcher: HL.Dispatcher(global)\n\targ: 372\n";
        let lua_cfg = r#"hl.bind("SUPER + SHIFT + Escape", hl.dsp.global("io.thinkanddo.app:think-and-do-stop"), { description = "Stop Think and Do" })"#;
        assert!(verify_stop_trigger_with_lua(
            "",
            true,
            Some(lua_binds),
            Some(lua_cfg),
            DEFAULT_APP_ID,
            STOP_SHORTCUT_ID
        )
        .is_ok());
    }

    #[test]
    fn restore_token_sanitize_persist_and_reject_symlinks() {
        assert_eq!(
            sanitize_restore_token("  tok_abc-123\n"),
            Some("tok_abc-123".to_string())
        );
        assert_eq!(sanitize_restore_token(""), None);
        assert_eq!(sanitize_restore_token("bad\ntoken"), None);
        assert_eq!(sanitize_restore_token(&"x".repeat(MAX_RESTORE_TOKEN_LEN + 1)), None);

        let dir = tempfile::tempdir().unwrap();
        let state_dir = dir.path().join("think-and-do");
        let tok_path = state_dir.join(RESTORE_TOKEN_FILENAME);

        save_restore_token_to(&tok_path, "tok_xyz_99").unwrap();
        assert_eq!(load_restore_token_from(&tok_path), Some("tok_xyz_99".to_string()));
        let mode = fs::symlink_metadata(&tok_path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let dir_mode = fs::symlink_metadata(&state_dir).unwrap().permissions().mode() & 0o777;
        assert_eq!(dir_mode, 0o700);

        // Overwrite updates cleanly.
        save_restore_token_to(&tok_path, "tok_new_42").unwrap();
        assert_eq!(load_restore_token_from(&tok_path), Some("tok_new_42".to_string()));

        // Symlink refused for both read and write.
        let link = state_dir.join("link-token");
        std::os::unix::fs::symlink(&tok_path, &link).unwrap();
        assert_eq!(load_restore_token_from(&link), None);
        assert!(save_restore_token_to(&link, "tok_evil").is_err());

        remove_restore_token_at(&tok_path);
        assert_eq!(load_restore_token_from(&tok_path), None);
    }
}
