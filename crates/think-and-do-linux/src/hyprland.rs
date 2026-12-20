//! Direct Hyprland Unix-socket IPC client (30 ms timeout) and pure parsers.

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
}
