//! Pure, headless-testable portal path escaping, response parsing, stream bounds,
//! and emergency-stop trigger verification rules.

use crate::hyprland::{has_global_stop_bind, has_lua_global_stop_bind};
use crate::protocol::error_code;
use std::time::Duration;

pub const DEFAULT_APP_ID: &str = "io.thinkanddo.app";
pub const STOP_SHORTCUT_ID: &str = "think-and-do-stop";
pub const PORTAL_CALL_TIMEOUT: Duration = Duration::from_secs(10);
pub const PORTAL_PICKER_TIMEOUT: Duration = Duration::from_secs(120);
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
}
