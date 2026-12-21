//! Direct Hyprland Unix-socket IPC client (30 ms timeout) and pure parsers.

use crate::portal_rules::StreamBounds;
use crate::protocol::ActiveWindowInfo;
use serde_json::Value;
use std::env;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const HYPR_IPC_TIMEOUT: Duration = Duration::from_millis(30);
const HYPRCTL_BINDS_TIMEOUT: Duration = Duration::from_secs(2);

pub fn is_hyprland_session() -> bool {
    env::var("HYPRLAND_INSTANCE_SIGNATURE")
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false)
}

fn socket_path() -> Option<PathBuf> {
    let sig = env::var("HYPRLAND_INSTANCE_SIGNATURE").ok()?;
    let xdg = env::var("XDG_RUNTIME_DIR").ok()?;
    let sig = sig.trim();
    let xdg = xdg.trim();
    if sig.is_empty() || xdg.is_empty() {
        return None;
    }
    Some(PathBuf::from(xdg).join("hypr").join(sig).join(".socket.sock"))
}

fn ipc_query(command: &str) -> Option<String> {
    let path = socket_path()?;
    let mut stream = UnixStream::connect(path).ok()?;
    stream.set_read_timeout(Some(HYPR_IPC_TIMEOUT)).ok()?;
    stream.set_write_timeout(Some(HYPR_IPC_TIMEOUT)).ok()?;
    stream.write_all(command.as_bytes()).ok()?;
    let mut buf = Vec::with_capacity(4096);
    stream.read_to_end(&mut buf).ok()?;
    String::from_utf8(buf).ok()
}

pub fn query_cursorpos() -> Option<(i32, i32)> {
    let raw = ipc_query("cursorpos")?;
    parse_cursorpos(&raw)
}

pub fn query_activewindow() -> Option<ActiveWindowInfo> {
    let raw = ipc_query("j/activewindow")?;
    parse_activewindow(&raw)
}

#[derive(Debug, Clone, PartialEq)]
pub struct MonitorInfo {
    pub name: String,
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
    pub scale: f64,
    pub transform: i32,
    pub focused: bool,
}

impl MonitorInfo {
    /// Compute logical bounds in global compositor coordinates, handling 90°/270° rotation.
    pub fn logical_bounds(&self) -> StreamBounds {
        let rot = self.transform.rem_euclid(4);
        let (eff_w, eff_h) = if rot == 1 || rot == 3 {
            (self.height as f64, self.width as f64)
        } else {
            (self.width as f64, self.height as f64)
        };
        let scale = if self.scale.is_finite() {
            self.scale.max(0.1)
        } else {
            1.0
        };
        StreamBounds {
            origin_x: self.x as f64,
            origin_y: self.y as f64,
            width: eff_w / scale,
            height: eff_h / scale,
        }
    }
}

pub fn query_focused_monitor() -> Option<MonitorInfo> {
    let raw = ipc_query("j/monitors")?;
    parse_focused_monitor(&raw)
}

/// Parse Hyprland `j/monitors` JSON array, returning the focused enabled monitor (or first enabled).
pub fn parse_focused_monitor(raw: &str) -> Option<MonitorInfo> {
    let val: Value = serde_json::from_str(raw.trim()).ok()?;
    let arr = val.as_array()?;
    let mut first_enabled: Option<MonitorInfo> = None;

    for entry in arr {
        let Some(obj) = entry.as_object() else {
            continue;
        };
        if obj.get("disabled").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        let name = obj
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let width = obj.get("width").and_then(Value::as_u64).unwrap_or(0) as u32;
        let height = obj.get("height").and_then(Value::as_u64).unwrap_or(0) as u32;
        if name.is_empty() || width == 0 || height == 0 {
            continue;
        }
        let x = obj.get("x").and_then(Value::as_i64).unwrap_or(0) as i32;
        let y = obj.get("y").and_then(Value::as_i64).unwrap_or(0) as i32;
        let raw_scale = obj.get("scale").and_then(Value::as_f64).unwrap_or(1.0);
        let scale = if raw_scale.is_finite() {
            raw_scale.max(0.1)
        } else {
            1.0
        };
        let transform = obj.get("transform").and_then(Value::as_i64).unwrap_or(0) as i32;
        let focused = obj.get("focused").and_then(Value::as_bool).unwrap_or(false);
        let info = MonitorInfo {
            name,
            x,
            y,
            width,
            height,
            scale,
            transform,
            focused,
        };
        if focused {
            return Some(info);
        }
        if first_enabled.is_none() {
            first_enabled = Some(info);
        }
    }

    first_enabled
}

pub fn query_window_count() -> Option<usize> {
    let raw = ipc_query("j/clients")?;
    parse_clients_count(&raw)
}

/// Run `hyprctl binds` (timeout 2 s) for startup global stop-shortcut verification.
pub fn query_binds() -> Option<String> {
    if let Some(raw) = ipc_query("binds") {
        if !raw.trim().is_empty() {
            return Some(raw);
        }
    }
    let mut child = Command::new("hyprctl")
        .arg("binds")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = Instant::now() + HYPRCTL_BINDS_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                let mut out = String::new();
                if let Some(mut stdout) = child.stdout.take() {
                    let _ = stdout.read_to_string(&mut out);
                }
                return Some(out);
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(_) => return None,
        }
    }
}

/// Parse Hyprland `cursorpos` response (`"640, 416"`).
pub fn parse_cursorpos(raw: &str) -> Option<(i32, i32)> {
    let mut parts = raw.trim().split(',');
    let x = parts.next()?.trim().parse::<i32>().ok()?;
    let y = parts.next()?.trim().parse::<i32>().ok()?;
    if parts.next().is_some() {
        return None;
    }
    Some((x, y))
}

/// Parse Hyprland `j/activewindow` JSON response.
pub fn parse_activewindow(raw: &str) -> Option<ActiveWindowInfo> {
    let val: Value = serde_json::from_str(raw.trim()).ok()?;
    let obj = val.as_object()?;
    let address = obj.get("address").and_then(Value::as_str).unwrap_or("");
    if address.is_empty() || address == "0x0" {
        return None;
    }
    let class = obj
        .get("class")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let title = obj
        .get("title")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let workspace = obj
        .get("workspace")
        .and_then(|w| w.get("id"))
        .and_then(Value::as_i64)
        .unwrap_or(0);
    Some(ActiveWindowInfo {
        class,
        title,
        address: address.to_string(),
        workspace,
    })
}

/// Parse Hyprland `j/clients` JSON array and return total window count.
pub fn parse_clients_count(raw: &str) -> Option<usize> {
    let val: Value = serde_json::from_str(raw.trim()).ok()?;
    Some(val.as_array()?.len())
}

/// Read `~/.config/hypr/bindings.lua` (respecting `$XDG_CONFIG_HOME`) for Lua global bind verification.
pub fn query_bindings_lua() -> Option<String> {
    let path = if let Ok(xdg) = env::var("XDG_CONFIG_HOME") {
        let trimmed = xdg.trim();
        if !trimmed.is_empty() {
            PathBuf::from(trimmed).join("hypr").join("bindings.lua")
        } else {
            PathBuf::from(env::var("HOME").ok()?).join(".config").join("hypr").join("bindings.lua")
        }
    } else {
        PathBuf::from(env::var("HOME").ok()?).join(".config").join("hypr").join("bindings.lua")
    };
    std::fs::read_to_string(path).ok()
}

/// Block parser verifying a real `global` dispatcher bind targets `<app_id>:<shortcut_id>`.
pub fn has_global_stop_bind(binds_output: &str, app_id: &str, shortcut_id: &str) -> bool {
    let target = format!("{app_id}:{shortcut_id}");
    let mut in_global = false;
    let mut arg_matched = false;

    for raw_line in binds_output.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line == "bind" || line.starts_with("bind ") || line.starts_with("bindd") {
            if in_global && arg_matched {
                return true;
            }
            in_global = false;
            arg_matched = false;
            continue;
        }
        if let Some((key, val)) = line.split_once(':') {
            let k = key.trim().to_ascii_lowercase();
            let v = val.trim();
            if k == "dispatcher" && v.eq_ignore_ascii_case("global") {
                in_global = true;
            } else if k == "arg" && v == target {
                arg_matched = true;
            }
        }
    }
    in_global && arg_matched
}

/// Verify an Omarchy Hyprland Lua global bind (`HL.Dispatcher(global)` with an opaque numeric arg)
/// by pairing the loaded `hyprctl binds` entry against the uncommented `bindings.lua` declaration.
pub fn has_lua_global_stop_bind(
    binds_output: &str,
    bindings_lua: &str,
    app_id: &str,
    shortcut_id: &str,
) -> bool {
    let target = format!("{app_id}:{shortcut_id}");
    let Some((lua_desc, lua_key)) = find_lua_global_bind_spec(bindings_lua, &target) else {
        return false;
    };

    let mut in_global = false;
    let mut has_arg = false;
    let mut desc = String::new();
    let mut key_name = String::new();

    let block_matches = |in_g: bool, arg_ok: bool, d: &str, k: &str| -> bool {
        if !in_g || !arg_ok {
            return false;
        }
        if let Some(ref expected_desc) = lua_desc {
            if d.trim().eq_ignore_ascii_case(expected_desc.trim()) {
                return true;
            }
        }
        if let Some(ref expected_key) = lua_key {
            if k.trim().eq_ignore_ascii_case(expected_key.trim()) {
                return true;
            }
        }
        false
    };

    for raw_line in binds_output.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line == "bind" || line.starts_with("bind ") || line.starts_with("bindd") {
            if block_matches(in_global, has_arg, &desc, &key_name) {
                return true;
            }
            in_global = false;
            has_arg = false;
            desc.clear();
            key_name.clear();
            continue;
        }
        if let Some((key, val)) = line.split_once(':') {
            let k = key.trim().to_ascii_lowercase();
            let v = val.trim();
            match k.as_str() {
                "dispatcher" => {
                    if v.eq_ignore_ascii_case("global")
                        || v.eq_ignore_ascii_case("hl.dispatcher(global)")
                    {
                        in_global = true;
                    }
                }
                "arg" => {
                    if !v.is_empty() {
                        has_arg = true;
                    }
                }
                "description" => desc = v.to_string(),
                "key" => key_name = v.to_string(),
                _ => {}
            }
        }
    }
    block_matches(in_global, has_arg, &desc, &key_name)
}

fn find_lua_global_bind_spec(bindings_lua: &str, target: &str) -> Option<(Option<String>, Option<String>)> {
    let double_needle = format!("\"{target}\"");
    let single_needle = format!("'{target}'");
    for raw_line in bindings_lua.lines() {
        let line = strip_lua_line_comment(raw_line).trim();
        if line.is_empty() || !line.contains("global") {
            continue;
        }
        if !line.contains(&double_needle) && !line.contains(&single_needle) {
            continue;
        }
        if !line.contains("hl.dsp.global") {
            continue;
        }
        let desc = extract_lua_description(line);
        let key = extract_lua_bind_key(line);
        if desc.is_some() || key.is_some() {
            return Some((desc, key));
        }
    }
    None
}

fn strip_lua_line_comment(line: &str) -> &str {
    let mut in_quote: Option<char> = None;
    let mut prev_escape = false;
    let mut chars = line.char_indices().peekable();
    while let Some((idx, ch)) = chars.next() {
        if let Some(q) = in_quote {
            if prev_escape {
                prev_escape = false;
            } else if ch == '\\' {
                prev_escape = true;
            } else if ch == q {
                in_quote = None;
            }
        } else if ch == '"' || ch == '\'' {
            in_quote = Some(ch);
        } else if ch == '-' {
            if let Some(&(_, '-')) = chars.peek() {
                return &line[..idx];
            }
        }
    }
    line
}

fn extract_lua_description(line: &str) -> Option<String> {
    let pos = line.find("description")?;
    let rest = line[pos + "description".len()..].trim_start();
    let rest = rest.strip_prefix('=')?.trim_start();
    extract_quoted_string(rest)
}

fn extract_lua_bind_key(line: &str) -> Option<String> {
    let pos = line.find("hl.bind")?;
    let rest = line[pos + "hl.bind".len()..].trim_start();
    let rest = rest.strip_prefix('(')?.trim_start();
    let chord = extract_quoted_string(rest)?;
    let last = chord.split('+').last()?.trim();
    if last.is_empty() {
        None
    } else {
        Some(last.to_string())
    }
}

fn extract_quoted_string(s: &str) -> Option<String> {
    let mut chars = s.chars();
    let quote = chars.next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let mut out = String::new();
    let mut escaped = false;
    for ch in chars {
        if escaped {
            out.push(ch);
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
        } else if ch == quote {
            return Some(out);
        } else {
            out.push(ch);
        }
    }
    None
}

/// Check physical mouse-move takeover using Euclidean squared distance (`>= threshold²`).
pub fn cursor_exceeded_threshold(
    baseline: (i32, i32),
    current: (i32, i32),
    threshold_px: u32,
) -> bool {
    let dx = (current.0 as i64) - (baseline.0 as i64);
    let dy = (current.1 as i64) - (baseline.1 as i64);
    let dist_sq = dx * dx + dy * dy;
    let thresh = threshold_px as i64;
    dist_sq >= thresh * thresh
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cursorpos_and_takeover_boundary() {
        assert_eq!(parse_cursorpos("640, 416\n"), Some((640, 416)));
        assert_eq!(parse_cursorpos("bad"), None);
        assert_eq!(parse_cursorpos("1, 2, 3"), None);

        assert!(!cursor_exceeded_threshold((100, 100), (147, 100), 48));
        assert!(cursor_exceeded_threshold((100, 100), (148, 100), 48));
        assert!(cursor_exceeded_threshold((0, 0), (34, 34), 48)); // 34²+34² = 2312 >= 2304
    }

    #[test]
    fn activewindow_and_clients_parsing() {
        let win = parse_activewindow(
            r#"{"address":"0xabc","class":"chromium","title":"Docs","workspace":{"id":2}}"#,
        )
        .unwrap();
        assert_eq!(win.class, "chromium");
        assert_eq!(win.title, "Docs");
        assert_eq!(win.workspace, 2);
        assert!(parse_activewindow(r#"{}"#).is_none());
        assert_eq!(parse_clients_count(r#"[{"a":1},{"a":2}]"#), Some(2));
    }

    #[test]
    fn binds_parser_accepts_valid_and_rejects_unrelated() {
        let sample = "\
bind
\tmodmask: 65
\tkey: Escape
\tdispatcher: exec
\targ: something-else

bind
\tmodmask: 65
\tkey: Escape
\tdispatcher: global
\targ: io.thinkanddo.app:think-and-do-stop
";
        assert!(has_global_stop_bind(
            sample,
            "io.thinkanddo.app",
            "think-and-do-stop"
        ));
        assert!(!has_global_stop_bind(
            sample,
            "io.thinkanddo.app",
            "other-shortcut"
        ));
    }

    #[test]
    fn lua_global_stop_bind_matches_omarchy_hyprctl_output() {
        let binds = "\
bind
\tflags: 
\tmodmask: 65
\tkey: A
\tdescription: Apps
\tdispatcher: HL.Dispatcher(global)
\targ: 364

bind
\tflags: 
\tmodmask: 65
\tkey: Escape
\tdescription: Stop Think and Do
\tdispatcher: HL.Dispatcher(global)
\targ: 372
";
        let lua = r#"
hl.bind("SUPER + SHIFT + Escape", hl.dsp.global("io.thinkanddo.app:think-and-do-stop"), { description = "Stop Think and Do" })
"#;
        assert!(has_lua_global_stop_bind(
            binds,
            lua,
            "io.thinkanddo.app",
            "think-and-do-stop"
        ));
        assert!(!has_lua_global_stop_bind(
            binds,
            "-- hl.bind(\"SUPER + SHIFT + Escape\", hl.dsp.global(\"io.thinkanddo.app:think-and-do-stop\"), { description = \"Stop Think and Do\" })\n",
            "io.thinkanddo.app",
            "think-and-do-stop"
        ));
        assert!(!has_lua_global_stop_bind(
            binds,
            r#"hl.bind("SUPER + SHIFT + Escape", hl.dsp.global("other.app:stop"), { description = "Stop Think and Do" })"#,
            "io.thinkanddo.app",
            "think-and-do-stop"
        ));
        assert!(!has_lua_global_stop_bind(
            "bind\n\tkey: A\n\tdescription: Apps\n\tdispatcher: HL.Dispatcher(global)\n\targ: 364\n",
            lua,
            "io.thinkanddo.app",
            "think-and-do-stop"
        ));
    }

    #[test]
    fn focused_monitor_hidpi_multimonitor_and_rotation() {
        let hidpi = r#"[
            {"name":"eDP-1","x":0,"y":0,"width":2560,"height":1664,"scale":2,"transform":0,"focused":true,"disabled":false}
        ]"#;
        let m1 = parse_focused_monitor(hidpi).unwrap();
        assert_eq!(m1.name, "eDP-1");
        assert_eq!(
            m1.logical_bounds(),
            StreamBounds {
                origin_x: 0.0,
                origin_y: 0.0,
                width: 1280.0,
                height: 832.0,
            }
        );

        let multi = r#"[
            {"name":"eDP-1","x":0,"y":0,"width":2560,"height":1664,"scale":2,"transform":0,"focused":false,"disabled":false},
            {"name":"DP-1","x":1280,"y":-100,"width":1920,"height":1080,"scale":1.5,"transform":0,"focused":true,"disabled":false}
        ]"#;
        let m2 = parse_focused_monitor(multi).unwrap();
        assert_eq!(m2.name, "DP-1");
        assert_eq!(
            m2.logical_bounds(),
            StreamBounds {
                origin_x: 1280.0,
                origin_y: -100.0,
                width: 1280.0,
                height: 720.0,
            }
        );

        let rotated_fallback = r#"[
            {"name":"HDMI-A-1","x":0,"y":0,"width":1920,"height":1080,"scale":1,"transform":0,"focused":false,"disabled":true},
            {"name":"DP-2","x":200,"y":300,"width":2560,"height":1440,"scale":2,"transform":1,"focused":false,"disabled":false}
        ]"#;
        let m3 = parse_focused_monitor(rotated_fallback).unwrap();
        assert_eq!(m3.name, "DP-2");
        assert_eq!(
            m3.logical_bounds(),
            StreamBounds {
                origin_x: 200.0,
                origin_y: 300.0,
                width: 720.0,
                height: 1280.0,
            }
        );

        assert!(parse_focused_monitor("[]").is_none());
        assert!(parse_focused_monitor("not-json").is_none());
    }
}
