//! Zero-picker native Hyprland active-monitor capture via `grim` (stdout only, zero disk I/O).

use crate::frame_codec::{parse_jpeg_dimensions, EncodedFrame, FrameError};
use crate::hyprland::{is_hyprland_session, query_focused_monitor, MonitorInfo};
use crate::pipewire_stream::FrameSource;
use crate::portal_rules::StreamBounds;
use crate::protocol::{now_ms, MAX_JPEG_BYTES};
use std::env;
use std::io::Read;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

const GRIM_CAPTURE_TIMEOUT: Duration = Duration::from_secs(3);
const GRIM_FALLBACK_QUALITY: u8 = 50;
const GRIM_MAX_STDOUT_BYTES: usize = 8 * 1024 * 1024;
const GRIM_MAX_STDERR_BYTES: usize = 8 * 1024;

#[derive(Debug, Clone)]
struct CachedMonitor {
    info: MonitorInfo,
    bounds: StreamBounds,
}

/// Captures the currently focused Hyprland monitor into memory using `grim -t jpeg -`.
pub struct GrimCapture {
    grim_bin: PathBuf,
    state: Mutex<CachedMonitor>,
}

fn is_executable_file(path: &Path) -> bool {
    match std::fs::metadata(path) {
        Ok(meta) => meta.is_file() && (meta.permissions().mode() & 0o111 != 0),
        Err(_) => false,
    }
}

pub fn find_grim_executable() -> Option<PathBuf> {
    if let Some(path_var) = env::var_os("PATH") {
        for dir in env::split_paths(&path_var) {
            let candidate = dir.join("grim");
            if is_executable_file(&candidate) {
                return Some(candidate);
            }
        }
    }
    let fallback = Path::new("/usr/bin/grim");
    if is_executable_file(fallback) {
        return Some(fallback.to_path_buf());
    }
    None
}

pub fn is_zero_picker_likely() -> bool {
    is_hyprland_session() && find_grim_executable().is_some()
}

/// Compute `grim -s` scale factor relative to the monitor's logical width, capped at native scale.
pub fn compute_grim_scale(mon: &MonitorInfo, max_frame_width: u32) -> f64 {
    let bounds = mon.logical_bounds();
    let target_w = max_frame_width.max(64) as f64;
    let logical_w = bounds.width.max(1.0);
    let native_scale = mon.scale.max(0.1);
    (target_w / logical_w).min(native_scale).max(0.1)
}

fn set_nonblocking(fd: libc::c_int) -> std::io::Result<()> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 {
        return Err(std::io::Error::last_os_error());
    }
    let rc = unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) };
    if rc < 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

fn read_nonblocking_chunk(
    reader: &mut impl Read,
    out: &mut Vec<u8>,
    max_bytes: usize,
) -> Result<bool, String> {
    let mut tmp = [0u8; 16384];
    loop {
        match reader.read(&mut tmp) {
            Ok(0) => return Ok(true),
            Ok(n) => {
                if out.len().saturating_add(n) > max_bytes {
                    return Err(format!("grim output exceeded {max_bytes} bytes"));
                }
                out.extend_from_slice(&tmp[..n]);
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(false),
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(format!("grim pipe read failed: {e}")),
        }
    }
}

fn kill_and_reap(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

/// Spawn and drain stdout/stderr concurrently via `poll(2)` so large JPEGs never deadlock pipes.
fn run_child_with_timeout(cmd: &mut Command, timeout: Duration) -> Result<Vec<u8>, String> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|e| format!("spawn grim: {e}"))?;
    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| "grim stdout pipe missing".to_string())?;
    let mut stderr = child
        .stderr
        .take()
        .ok_or_else(|| "grim stderr pipe missing".to_string())?;

    if let Err(e) = set_nonblocking(stdout.as_raw_fd()).and_then(|()| set_nonblocking(stderr.as_raw_fd())) {
        kill_and_reap(&mut child);
        return Err(format!("configure grim pipes: {e}"));
    }

    let deadline = Instant::now() + timeout;
    let mut out_buf = Vec::with_capacity(128 * 1024);
    let mut err_buf = Vec::new();
    let mut out_eof = false;
    let mut err_eof = false;

    while !out_eof || !err_eof {
        let now = Instant::now();
        if now >= deadline {
            kill_and_reap(&mut child);
            return Err(format!("grim timed out after {} ms", timeout.as_millis()));
        }
        let rem_ms = (deadline - now)
            .as_millis()
            .clamp(1, i32::MAX as u128) as i32;

        let mut pfds = [
            libc::pollfd {
                fd: if out_eof { -1 } else { stdout.as_raw_fd() },
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: if err_eof { -1 } else { stderr.as_raw_fd() },
                events: libc::POLLIN,
                revents: 0,
            },
        ];

        let rc = unsafe { libc::poll(pfds.as_mut_ptr(), pfds.len() as libc::nfds_t, rem_ms) };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            kill_and_reap(&mut child);
            return Err(format!("grim poll failed: {err}"));
        }
        if rc == 0 {
            kill_and_reap(&mut child);
            return Err(format!("grim timed out after {} ms", timeout.as_millis()));
        }

        if !out_eof && pfds[0].revents != 0 {
            match read_nonblocking_chunk(&mut stdout, &mut out_buf, GRIM_MAX_STDOUT_BYTES) {
                Ok(eof) => out_eof = eof,
                Err(msg) => {
                    kill_and_reap(&mut child);
                    return Err(msg);
                }
            }
        }
        if !err_eof && pfds[1].revents != 0 {
            match read_nonblocking_chunk(&mut stderr, &mut err_buf, GRIM_MAX_STDERR_BYTES) {
                Ok(eof) => err_eof = eof,
                Err(_) => {
                    err_eof = true;
                }
            }
        }
    }

    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    kill_and_reap(&mut child);
                    return Err(format!("grim timed out after {} ms", timeout.as_millis()));
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(e) => {
                kill_and_reap(&mut child);
                return Err(format!("grim wait failed: {e}"));
            }
        }
    };

    if !status.success() {
        let stderr_msg = String::from_utf8_lossy(&err_buf).trim().to_string();
        return Err(if stderr_msg.is_empty() {
            format!("grim exited with {status}")
        } else {
            format!("grim exited with {status}: {stderr_msg}")
        });
    }
    Ok(out_buf)
}

impl GrimCapture {
    pub fn probe() -> Option<Self> {
        if !is_hyprland_session() {
            return None;
        }
        let grim_bin = find_grim_executable()?;
        let info = query_focused_monitor()?;
        let bounds = info.logical_bounds();
        Some(Self {
            grim_bin,
            state: Mutex::new(CachedMonitor { info, bounds }),
        })
    }

    fn resolve_active_monitor(&self) -> Result<CachedMonitor, String> {
        if let Some(fresh) = query_focused_monitor() {
            let cached = CachedMonitor {
                bounds: fresh.logical_bounds(),
                info: fresh,
            };
            if let Ok(mut guard) = self.state.lock() {
                *guard = cached.clone();
            }
            return Ok(cached);
        }
        self.state
            .lock()
            .map(|g| g.clone())
            .map_err(|_| "grim monitor cache poisoned".to_string())
    }

    fn capture_once(&self, monitor_name: &str, scale_str: &str, quality: u8) -> Result<Vec<u8>, String> {
        let mut cmd = Command::new(&self.grim_bin);
        cmd.arg("-c")
            .arg("-o")
            .arg(monitor_name)
            .arg("-s")
            .arg(scale_str)
            .arg("-t")
            .arg("jpeg")
            .arg("-q")
            .arg(quality.clamp(1, 100).to_string())
            .arg("-");
        run_child_with_timeout(&mut cmd, GRIM_CAPTURE_TIMEOUT)
    }
}

impl FrameSource for GrimCapture {
    fn encode_latest(&self, max_frame_width: u32, quality: u8) -> Result<EncodedFrame, String> {
        let cached = self.resolve_active_monitor()?;
        let scale = compute_grim_scale(&cached.info, max_frame_width);
        let scale_str = format!("{scale:.4}");
        let q_first = quality.clamp(40, 95);

        let first_bytes = self.capture_once(&cached.info.name, &scale_str, q_first)?;
        let (jpeg, used_quality) = if first_bytes.len() <= MAX_JPEG_BYTES {
            (first_bytes, q_first)
        } else {
            let fallback_q = q_first.min(GRIM_FALLBACK_QUALITY);
            if fallback_q < q_first {
                let retry_bytes = self.capture_once(&cached.info.name, &scale_str, fallback_q)?;
                if retry_bytes.len() > MAX_JPEG_BYTES {
                    return Err(FrameError::TooLarge(retry_bytes.len()).to_string());
                }
                (retry_bytes, fallback_q)
            } else {
                return Err(FrameError::TooLarge(first_bytes.len()).to_string());
            }
        };

        let (width, height) = parse_jpeg_dimensions(&jpeg).map_err(|e| e.to_string())?;
        Ok(EncodedFrame {
            width,
            height,
            quality: used_quality,
            captured_ms: now_ms(),
            jpeg,
        })
    }

    fn raw_dims(&self) -> (u32, u32) {
        self.state
            .lock()
            .map(|g| (g.info.width, g.info.height))
            .unwrap_or((1280, 832))
    }

    fn current_bounds(&self) -> Option<StreamBounds> {
        self.state.lock().ok().map(|g| g.bounds)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scale_targets_logical_width_and_caps_at_native_scale() {
        let hidpi = MonitorInfo {
            name: "DP-1".to_string(),
            x: 0,
            y: 0,
            width: 2560,
            height: 1664,
            scale: 2.0,
            transform: 0,
            focused: true,
        };
        assert!((compute_grim_scale(&hidpi, 1280) - 1.0).abs() < 1e-6);
        assert!((compute_grim_scale(&hidpi, 1152) - 0.9).abs() < 1e-6);
        assert!((compute_grim_scale(&hidpi, 2560) - 2.0).abs() < 1e-6);
        assert!((compute_grim_scale(&hidpi, 3840) - 2.0).abs() < 1e-6);
        assert!((compute_grim_scale(&hidpi, 64) - 0.1).abs() < 1e-6);

        let fhd = MonitorInfo {
            name: "DP-2".to_string(),
            x: 1280,
            y: 0,
            width: 1920,
            height: 1080,
            scale: 1.0,
            transform: 0,
            focused: true,
        };
        assert!((compute_grim_scale(&fhd, 1280) - (1280.0 / 1920.0)).abs() < 1e-6);

        let rotated = MonitorInfo {
            name: "DP-3".to_string(),
            x: 0,
            y: 0,
            width: 2560,
            height: 1440,
            scale: 2.0,
            transform: 1,
            focused: true,
        };
        // Logical width after 90-degree rotation is 1440 / 2 = 720.
        assert!((compute_grim_scale(&rotated, 1280) - (1280.0 / 720.0)).abs() < 1e-6);
        assert!((compute_grim_scale(&rotated, 1600) - 2.0).abs() < 1e-6);
    }

    #[test]
    fn bounded_runner_handles_large_stdout_and_kills_on_timeout() {
        let mut big = Command::new("sh");
        big.arg("-c").arg("head -c 200000 /dev/zero");
        let out = run_child_with_timeout(&mut big, Duration::from_secs(2)).unwrap();
        assert_eq!(out.len(), 200_000);

        let mut slow = Command::new("sh");
        slow.arg("-c").arg("sleep 5");
        let t0 = Instant::now();
        let err = run_child_with_timeout(&mut slow, Duration::from_millis(120)).unwrap_err();
        assert!(err.contains("timed out"));
        assert!(t0.elapsed() < Duration::from_secs(2));
    }
}
