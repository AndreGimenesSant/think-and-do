//! CLI parsing, `control.sock` client, and the 50 ms persistent host daemon event loop.

use crate::grim_capture::{is_zero_picker_likely, GrimCapture};
use crate::hyprland::{cursor_exceeded_threshold, query_activewindow, query_cursorpos, query_window_count};
use crate::overlay::{OverlayStore, PendingApproval};
use crate::pipewire_stream::{FakeFrameSource, FrameSource};
use crate::portal_rules::StreamBounds;
use crate::portals::GlobalStopMonitor;
use crate::wl_input::WaylandVirtualInput;
use crate::protocol::{
    build_envelope, chmod_0600, decode_control_request, decode_envelope, encode_control_reply,
    encode_envelope, ensure_runtime_paths, error_code, make_screen_frame_body, now_ms,
    read_ndjson_line, remove_if_exists, resolve_runtime_dir, verify_peer_uid, ActionBatch,
    ControlReply, ControlRequest, DisplayInfo, Envelope, RuntimePaths, BRAIN_MAX_LINE_BYTES,
    CONTROL_MAX_LINE_BYTES,
};
use crate::wl_input::{FakeInput, InputBackend, OutputRect, ReadOnlyInput};
use serde_json::{json, Value};
use std::env;
use std::io::{BufReader, ErrorKind, Read, Write};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

const LOOP_TICK: Duration = Duration::from_millis(50);
const FRAME_POLL_INTERVAL: Duration = Duration::from_millis(1200);
const STARTUP_ENGINE_TIMEOUT: Duration = Duration::from_secs(15);
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
const ENGINE_WRITE_TIMEOUT: Duration = Duration::from_secs(5);
const CONTROL_READ_TIMEOUT: Duration = Duration::from_secs(2);
const RECONNECT_INITIAL: Duration = Duration::from_secs(2);
const RECONNECT_MAX: Duration = Duration::from_secs(10);

static SIGNAL_STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    SIGNAL_STOP.store(true, Ordering::SeqCst);
}

fn install_signal_handlers() {
    SIGNAL_STOP.store(false, Ordering::SeqCst);
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = handle_signal as *const () as usize;
        libc::sigemptyset(&mut sa.sa_mask);
        sa.sa_flags = 0;
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PrimaryAction {
    Daemon,
    Send(String),
    Stop,
    SetMode(String),
    Approve { id: String, allow: bool },
    ClearOverlay,
    Status,
    Quit,
}

#[derive(Debug, Clone)]
pub struct CliArgs {
    pub action: PrimaryAction,
    pub mode: String,
    pub allow_drive: bool,
    pub wait: bool,
    pub replace: bool,
    pub chained: Option<String>,
    pub runtime_dir: Option<PathBuf>,
    pub max_frame_width: u32,
    pub takeover_px: u32,
    pub seconds: u64,
    pub fake: bool,
}

pub fn parse_args<I: IntoIterator<Item = String>>(iter: I) -> Result<CliArgs, String> {
    let args: Vec<String> = iter.into_iter().collect();
    let mut action: Option<PrimaryAction> = None;
    let mut mode: Option<String> = None;
    let mut allow_drive = false;
    let mut wait = false;
    let mut replace = false;
    let mut chained: Option<String> = None;
    let mut runtime_dir: Option<PathBuf> = None;
    let mut max_frame_width: u32 = 1152;
    let mut takeover_px: u32 = 48;
    let mut seconds: u64 = 120;
    let mut fake = false;

    let set_action = |slot: &mut Option<PrimaryAction>, next: PrimaryAction| -> Result<(), String> {
        if slot.is_some() {
            return Err("exactly one primary action flag may be specified".to_string());
        }
        *slot = Some(next);
        Ok(())
    };

    let mut i = 1;
    while i < args.len() {
        let arg = args[i].as_str();
        let next_val = |idx: &mut usize, flag: &str| -> Result<String, String> {
            *idx += 1;
            args.get(*idx)
                .cloned()
                .ok_or_else(|| format!("missing argument for {flag}"))
        };
        match arg {
            "--daemon" => set_action(&mut action, PrimaryAction::Daemon)?,
            "--send" => {
                let text = next_val(&mut i, "--send")?;
                set_action(&mut action, PrimaryAction::Send(text))?;
            }
            "--stop" => set_action(&mut action, PrimaryAction::Stop)?,
            "--set-mode" => {
                let m = next_val(&mut i, "--set-mode")?;
                if !matches!(m.as_str(), "drive" | "guide" | "answer") {
                    return Err(format!("invalid mode '{m}'"));
                }
                set_action(&mut action, PrimaryAction::SetMode(m))?;
            }
            "--approve" => {
                let id = next_val(&mut i, "--approve")?;
                let decision = next_val(&mut i, "--approve <id>")?;
                let allow = match decision.to_ascii_lowercase().as_str() {
                    "yes" | "y" | "allow" | "true" => true,
                    "no" | "n" | "deny" | "false" => false,
                    _ => return Err("--approve decision must be 'yes' or 'no'".to_string()),
                };
                set_action(&mut action, PrimaryAction::Approve { id, allow })?;
            }
            "--clear-overlay" => set_action(&mut action, PrimaryAction::ClearOverlay)?,
            "--status" => set_action(&mut action, PrimaryAction::Status)?,
            "--quit" => set_action(&mut action, PrimaryAction::Quit)?,
            "--mode" => {
                let m = next_val(&mut i, "--mode")?;
                if !matches!(m.as_str(), "drive" | "guide" | "answer") {
                    return Err(format!("invalid mode '{m}'"));
                }
                mode = Some(m);
            }
            "--allow-drive" => allow_drive = true,
            "--wait" => wait = true,
            "--replace" => replace = true,
            "--chained" => {
                chained = Some(next_val(&mut i, "--chained")?);
            }
            "--runtime-dir" => runtime_dir = Some(PathBuf::from(next_val(&mut i, "--runtime-dir")?)),
            "--max-frame-width" => {
                let v = next_val(&mut i, "--max-frame-width")?
                    .parse::<u32>()
                    .map_err(|_| "--max-frame-width must be an integer".to_string())?;
                max_frame_width = v.clamp(640, 2560);
            }
            "--takeover-px" => {
                let v = next_val(&mut i, "--takeover-px")?
                    .parse::<u32>()
                    .map_err(|_| "--takeover-px must be an integer".to_string())?;
                takeover_px = v.max(16);
            }
            "--seconds" => {
                let v = next_val(&mut i, "--seconds")?
                    .parse::<u64>()
                    .map_err(|_| "--seconds must be an integer".to_string())?;
                seconds = v.max(1);
            }
            "--fake" => fake = true,
            "-h" | "--help" => return Err("usage: think-and-do-linux <--daemon|--send TEXT|--stop|--set-mode MODE|--approve ID yes|no|--clear-overlay|--status|--quit> [options]".to_string()),
            other => return Err(format!("unknown flag '{other}'")),
        }
        i += 1;
    }

    let action = action.ok_or_else(|| "missing primary action flag".to_string())?;
    let resolved_mode = match mode {
        Some(m) => m,
        None => {
            if allow_drive {
                "drive".to_string()
            } else {
                "guide".to_string()
            }
        }
    };
    if matches!(action, PrimaryAction::Daemon) && resolved_mode == "drive" && !allow_drive {
        return Err("--mode drive requires explicit --allow-drive".to_string());
    }

    Ok(CliArgs {
        action,
        mode: resolved_mode,
        allow_drive,
        wait,
        replace,
        chained,
        runtime_dir,
        max_frame_width,
        takeover_px,
        seconds,
        fake,
    })
}

pub fn run_cli<I: IntoIterator<Item = String>>(args: I) -> i32 {
    let parsed = match parse_args(args) {
        Ok(p) => p,
        Err(msg) => {
            eprintln!("{msg}");
            return 2;
        }
    };
    match parsed.action {
        PrimaryAction::Daemon => match run_daemon(&parsed) {
            Ok(()) => 0,
            Err(err) => {
                eprintln!("{err}");
                1
            }
        },
        _ => match run_control_client(&parsed) {
            Ok(ok) => {
                if ok {
                    0
                } else {
                    1
                }
            }
            Err(err) => {
                eprintln!("{err}");
                1
            }
        },
    }
}

fn run_control_client(args: &CliArgs) -> Result<bool, String> {
    let root = resolve_runtime_dir(args.runtime_dir.as_deref())?;
    let sock = root.join("control.sock");
    let mut stream = UnixStream::connect(&sock)
        .map_err(|e| format!("cannot connect {}: {e}", sock.display()))?;
    let timeout = if args.wait {
        Duration::from_secs(args.seconds + 5)
    } else {
        Duration::from_secs(10)
    };
    stream.set_read_timeout(Some(timeout)).ok();
    stream.set_write_timeout(Some(Duration::from_secs(5))).ok();

    let payload = match &args.action {
        PrimaryAction::Send(text) => {
            let chained_val: Value = args
                .chained
                .as_deref()
                .and_then(|s| serde_json::from_str(s).ok())
                .unwrap_or(Value::Null);
            json!({
                "v": 1,
                "op": "submit",
                "text": text,
                "wait": args.wait,
                "replace_active": args.replace,
                "source": "cli",
                "chained_from": chained_val,
            })
        }
        PrimaryAction::Stop => json!({"v": 1, "op": "halt", "reason": "cli"}),
        PrimaryAction::SetMode(m) => json!({"v": 1, "op": "switch_mode", "mode": m}),
        PrimaryAction::Approve { id, allow } => {
            json!({"v": 1, "op": "approve", "approval_id": id, "allow": allow})
        }
        PrimaryAction::ClearOverlay => json!({"v": 1, "op": "clear_overlay"}),
        PrimaryAction::Status => json!({"v": 1, "op": "status"}),
        PrimaryAction::Quit => json!({"v": 1, "op": "shutdown"}),
        PrimaryAction::Daemon => unreachable!(),
    };
    let mut line = serde_json::to_vec(&payload).map_err(|e| e.to_string())?;
    line.push(b'\n');
    stream.write_all(&line).map_err(|e| e.to_string())?;

    let mut reader = BufReader::new(stream);
    match read_ndjson_line(&mut reader, CONTROL_MAX_LINE_BYTES).map_err(|e| e.to_string())? {
        Ok(Some(bytes)) => {
            let reply: ControlReply = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
            if matches!(args.action, PrimaryAction::Status) {
                if let Some(st) = &reply.state {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(st).unwrap_or_else(|_| st.to_string())
                    );
                }
            } else if !reply.ok {
                if let Some(err) = &reply.error {
                    eprintln!("{err}");
                }
            }
            Ok(reply.ok)
        }
        Ok(None) => Err("empty reply from control.sock".to_string()),
        Err(e) => Err(e.to_string()),
    }
}

fn config_toml_path() -> Option<PathBuf> {
    if let Ok(xdg) = env::var("XDG_CONFIG_HOME") {
        let p = PathBuf::from(xdg.trim());
        if p.is_absolute() {
            return Some(p.join("think-and-do").join("config.toml"));
        }
    }
    let home = env::var("HOME").ok()?;
    let p = PathBuf::from(home.trim());
    if !p.is_absolute() {
        return None;
    }
    Some(p.join(".config").join("think-and-do").join("config.toml"))
}

/// Extract top-level `language = "..."` from `config.toml`, ignoring sections and inline comments.
fn parse_config_language(raw: &str) -> Option<&'static str> {
    for raw_line in raw.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if line.starts_with('[') {
            break;
        }
        let Some((key, val_part)) = line.split_once('=') else {
            continue;
        };
        if key.trim() != "language" {
            continue;
        }
        let rest = val_part.trim_start();
        let quote = rest.chars().next()?;
        if quote != '"' && quote != '\'' {
            return None;
        }
        let after_open = &rest[quote.len_utf8()..];
        let end_idx = after_open.find(quote)?;
        let val = after_open[..end_idx].trim().to_ascii_lowercase();
        if val.starts_with("pt") {
            return Some("pt");
        }
        if val.starts_with("en") {
            return Some("en");
        }
        return None;
    }
    None
}

fn detect_ui_lang() -> &'static str {
    if let Ok(explicit) = env::var("THINK_AND_DO_LANG") {
        let low = explicit.trim().to_ascii_lowercase();
        if !low.is_empty() {
            return if low.starts_with("pt") { "pt" } else { "en" };
        }
    }
    if let Some(path) = config_toml_path() {
        if let Ok(raw) = std::fs::read_to_string(path) {
            if let Some(lang) = parse_config_language(&raw) {
                return lang;
            }
        }
    }
    for var in ["LC_ALL", "LANG"] {
        if let Ok(val) = env::var(var) {
            let low = val.trim().to_ascii_lowercase();
            if !low.is_empty() {
                return if low.starts_with("pt") { "pt" } else { "en" };
            }
        }
    }
    "en"
}

struct Waiter {
    stream: UnixStream,
    deadline: Instant,
    notes: Vec<String>,
    steps_run: u32,
}

fn write_all_with_timeout(
    stream: &mut UnixStream,
    bytes: &[u8],
    timeout: Duration,
) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    let mut written = 0usize;
    while written < bytes.len() {
        match stream.write(&bytes[written..]) {
            Ok(0) => return Err("engine closed connection during write".to_string()),
            Ok(n) => written += n,
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) if e.kind() == ErrorKind::WouldBlock || e.kind() == ErrorKind::TimedOut => {
                let now = Instant::now();
                if now >= deadline {
                    return Err("engine write timed out".to_string());
                }
                let rem_ms = (deadline - now)
                    .as_millis()
                    .clamp(1, i32::MAX as u128) as i32;
                let mut pfd = libc::pollfd {
                    fd: stream.as_raw_fd(),
                    events: libc::POLLOUT,
                    revents: 0,
                };
                let rc = unsafe { libc::poll(&mut pfd, 1, rem_ms) };
                if rc == 0 {
                    return Err("engine write timed out".to_string());
                }
                if rc < 0 {
                    let err = std::io::Error::last_os_error();
                    if err.kind() == ErrorKind::Interrupted {
                        continue;
                    }
                    return Err(format!("engine write poll error: {err}"));
                }
                if (pfd.revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL)) != 0
                    && (pfd.revents & libc::POLLOUT) == 0
                {
                    return Err("engine socket closed during write".to_string());
                }
            }
            Err(e) => return Err(format!("engine write error: {e}")),
        }
    }
    Ok(())
}

struct EngineConn {
    stream: UnixStream,
    recv_buf: Vec<u8>,
    oversized_discard: bool,
    broken: bool,
    session_id: String,
}

impl EngineConn {
    fn connect_and_handshake(
        paths: &RuntimePaths,
        mode: &str,
        drive_permitted: bool,
        ui_lang: &str,
        displays: &[DisplayInfo],
        caps: &[&str],
        startup_budget: Duration,
    ) -> Result<Self, String> {
        let deadline = Instant::now() + startup_budget;
        let mut stream = loop {
            match UnixStream::connect(&paths.brain_sock) {
                Ok(s) => break s,
                Err(e) => {
                    if Instant::now() >= deadline {
                        return Err(format!(
                            "cannot connect to {}: {e}",
                            paths.brain_sock.display()
                        ));
                    }
                    thread::sleep(Duration::from_millis(250));
                }
            }
        };
        let _ = verify_peer_uid(&stream, None).map_err(|e| e.to_string())?;
        stream.set_read_timeout(Some(HANDSHAKE_TIMEOUT)).ok();
        stream.set_write_timeout(Some(ENGINE_WRITE_TIMEOUT)).ok();

        let open_env = build_envelope(
            "open_session",
            None,
            json!({
                "client_name": "think-and-do-linux/1.0",
                "mode": mode,
                "drive_permitted": drive_permitted,
                "confirmations": null,
                "ui_lang": ui_lang,
                "capabilities": caps,
                "displays": displays,
            }),
        );
        let wire = encode_envelope(&open_env, BRAIN_MAX_LINE_BYTES).map_err(|e| e.to_string())?;
        write_all_with_timeout(&mut stream, &wire, ENGINE_WRITE_TIMEOUT)?;

        let mut reader = BufReader::new(stream);
        let raw = read_ndjson_line(&mut reader, BRAIN_MAX_LINE_BYTES)
            .map_err(|e| format!("handshake read failed: {e}"))?
            .map_err(|e| e.to_string())?
            .ok_or_else(|| "engine closed connection during handshake".to_string())?;
        let env = decode_envelope(&raw, BRAIN_MAX_LINE_BYTES).map_err(|e| e.to_string())?;
        if env.msg != "session_ready" {
            return Err(format!("expected session_ready, got '{}'", env.msg));
        }
        let session_id = env
            .body
            .get("session_id")
            .and_then(Value::as_str)
            .or(env.sid.as_deref())
            .unwrap_or("")
            .to_string();

        // Preserve any bytes that arrived after the session_ready newline in the same read().
        let leftover = reader.buffer().to_vec();
        let stream = reader.into_inner();
        stream
            .set_nonblocking(true)
            .map_err(|e| e.to_string())?;
        Ok(Self {
            stream,
            recv_buf: leftover,
            oversized_discard: false,
            broken: false,
            session_id,
        })
    }

    fn send(&mut self, msg: &str, body: Value) -> Result<(), String> {
        if self.broken {
            return Err("engine connection broken".to_string());
        }
        let sid = if self.session_id.is_empty() {
            None
        } else {
            Some(self.session_id.as_str())
        };
        let env = build_envelope(msg, sid, body);
        let wire = encode_envelope(&env, BRAIN_MAX_LINE_BYTES).map_err(|e| e.to_string())?;
        // Never leave a partial NDJSON line in the kernel buffer: poll POLLOUT until complete
        // or mark the connection broken so the daemon reconnects cleanly.
        if let Err(err) = write_all_with_timeout(&mut self.stream, &wire, ENGINE_WRITE_TIMEOUT) {
            self.broken = true;
            return Err(err);
        }
        Ok(())
    }

    fn pop_buffered_line(&mut self) -> Option<Result<Vec<u8>, crate::protocol::ProtocolError>> {
        if self.oversized_discard {
            if let Some(pos) = self.recv_buf.iter().position(|&b| b == b'\n') {
                self.recv_buf.drain(0..=pos);
                self.oversized_discard = false;
                return Some(Err(crate::protocol::ProtocolError::new(
                    error_code::FRAME_TOO_LARGE,
                    format!("NDJSON line exceeds {BRAIN_MAX_LINE_BYTES} bytes"),
                    true,
                )));
            }
            self.recv_buf.clear();
            return None;
        }
        if let Some(pos) = self.recv_buf.iter().position(|&b| b == b'\n') {
            if pos + 1 > BRAIN_MAX_LINE_BYTES {
                self.recv_buf.drain(0..=pos);
                return Some(Err(crate::protocol::ProtocolError::new(
                    error_code::FRAME_TOO_LARGE,
                    format!("NDJSON line exceeds {BRAIN_MAX_LINE_BYTES} bytes"),
                    true,
                )));
            }
            let line: Vec<u8> = self.recv_buf.drain(0..=pos).collect();
            return Some(Ok(line));
        }
        if self.recv_buf.len() > BRAIN_MAX_LINE_BYTES {
            self.recv_buf.clear();
            self.oversized_discard = true;
        }
        None
    }

    /// Non-blocking poll for incoming envelopes, retaining partial lines across `WouldBlock`.
    fn try_recv(&mut self) -> Result<Option<Envelope>, String> {
        if self.broken {
            return Err("engine connection broken".to_string());
        }
        if self.pop_buffered_line_ready() {
            return self.decode_next_buffered();
        }

        let mut tmp = [0u8; 16384];
        loop {
            match self.stream.read(&mut tmp) {
                Ok(0) => {
                    self.broken = true;
                    return Err("engine closed connection".to_string());
                }
                Ok(n) => {
                    if self.oversized_discard {
                        if let Some(pos) = tmp[..n].iter().position(|&b| b == b'\n') {
                            self.oversized_discard = false;
                            self.recv_buf.extend_from_slice(&tmp[pos + 1..n]);
                            self.send(
                                "fault",
                                json!({
                                    "code": error_code::FRAME_TOO_LARGE,
                                    "message": format!("NDJSON line exceeds {BRAIN_MAX_LINE_BYTES} bytes"),
                                    "recoverable": true
                                }),
                            )?;
                            return Ok(None);
                        }
                        continue;
                    }
                    self.recv_buf.extend_from_slice(&tmp[..n]);
                    if tmp[..n].contains(&b'\n') {
                        break;
                    }
                    if self.recv_buf.len() > BRAIN_MAX_LINE_BYTES {
                        self.recv_buf.clear();
                        self.oversized_discard = true;
                    }
                }
                Err(e) if e.kind() == ErrorKind::WouldBlock || e.kind() == ErrorKind::TimedOut => {
                    break;
                }
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) => {
                    self.broken = true;
                    return Err(format!("engine read error: {e}"));
                }
            }
        }
        self.decode_next_buffered()
    }

    fn pop_buffered_line_ready(&self) -> bool {
        self.recv_buf.contains(&b'\n')
    }

    fn decode_next_buffered(&mut self) -> Result<Option<Envelope>, String> {
        match self.pop_buffered_line() {
            Some(Ok(bytes)) => {
                let env = decode_envelope(&bytes, BRAIN_MAX_LINE_BYTES)
                    .map_err(|e| format!("protocol error: {e}"))?;
                Ok(Some(env))
            }
            Some(Err(pe)) => {
                if pe.recoverable {
                    self.send(
                        "fault",
                        json!({"code": pe.code, "message": pe.message, "recoverable": true}),
                    )?;
                    Ok(None)
                } else {
                    self.broken = true;
                    Err(pe.to_string())
                }
            }
            None => Ok(None),
        }
    }
}

struct HostBackends {
    frame_source: Box<dyn FrameSource + Send>,
    input: Box<dyn InputBackend + Send>,
    stream_bounds: StreamBounds,
    stop_rx: Receiver<String>,
    _keep_alive: Vec<Box<dyn std::any::Any + Send>>,
}

fn init_fake_backends(args: &CliArgs) -> HostBackends {
    let (_tx, rx) = mpsc::channel();
    let input: Box<dyn InputBackend + Send> = if args.allow_drive {
        Box::new(FakeInput::default())
    } else {
        Box::new(ReadOnlyInput)
    };
    HostBackends {
        frame_source: Box::new(FakeFrameSource::new(1280, 832)),
        input,
        stream_bounds: StreamBounds {
            origin_x: 0.0,
            origin_y: 0.0,
            width: 1280.0,
            height: 832.0,
        },
        stop_rx: rx,
        _keep_alive: Vec::new(),
    }
}

fn init_real_backends(
    args: &CliArgs,
    paths: &RuntimePaths,
    cancel: &AtomicBool,
) -> Result<HostBackends, String> {
    let (stop_tx, stop_rx) = mpsc::channel();
    let mut keep_alive: Vec<Box<dyn std::any::Any + Send>> = Vec::new();

    let native_wl = if args.allow_drive {
        WaylandVirtualInput::connect(&paths.root).ok()
    } else {
        None
    };
    let need_rd = args.allow_drive && native_wl.is_none();

    // Fast zero-picker path: native Hyprland + grim stdout capture when RemoteDesktop isn't needed.
    if !need_rd {
        if let Some(grim) = GrimCapture::probe() {
            match grim.encode_latest(args.max_frame_width, 65) {
                Ok(_) => {
                    if cancel.load(Ordering::Acquire) {
                        return Err(format!(
                            "{}: startup cancelled",
                            error_code::PORTAL_CANCELLED
                        ));
                    }
                    if args.allow_drive {
                        match GlobalStopMonitor::start(stop_tx.clone(), cancel) {
                            Ok(monitor) => keep_alive.push(Box::new(monitor)),
                            Err(e) if e.code == error_code::PORTAL_CANCELLED => {
                                return Err(format!("{}: {}", e.code, e.message));
                            }
                            Err(e) => {
                                eprintln!(
                                    "warning: global stop shortcut unavailable ({e}); continuing with control.sock/UI stop and mouse takeover"
                                );
                            }
                        }
                    }
                    let bounds = grim.current_bounds().unwrap_or(StreamBounds {
                        origin_x: 0.0,
                        origin_y: 0.0,
                        width: 1280.0,
                        height: 832.0,
                    });
                    let input: Box<dyn InputBackend + Send> = if !args.allow_drive {
                        Box::new(ReadOnlyInput)
                    } else if let Some(wl) = native_wl {
                        Box::new(wl)
                    } else {
                        unreachable!("need_rd is false when allow_drive is true only if native_wl is Some")
                    };
                    return Ok(HostBackends {
                        frame_source: Box::new(grim),
                        input,
                        stream_bounds: bounds,
                        stop_rx,
                        _keep_alive: keep_alive,
                    });
                }
                Err(err) => {
                    eprintln!(
                        "warning: grim zero-picker capture probe failed ({err}); falling back to ScreenCast portal"
                    );
                }
            }
        }
    }

    #[cfg(feature = "pipewire")]
    {
        use crate::pipewire_stream::PipeWireCapture;
        use crate::portal_rules::{resolve_stream_bounds, PIPEWIRE_FIRST_FRAME_TIMEOUT};
        use crate::portals::{open_screencast, RemoteDesktopInput};

        // Always open ScreenCast FIRST so GlobalShortcuts never blocks or prevents the display picker.
        let sc =
            open_screencast(need_rd, cancel).map_err(|e| format!("{}: {}", e.code, e.message))?;
        if cancel.load(Ordering::Acquire) {
            return Err(format!("{}: portal setup cancelled", error_code::PORTAL_CANCELLED));
        }

        let pw_fd = sc
            .pw_fd
            .try_clone()
            .map_err(|e| format!("dup pipewire fd: {e}"))?;
        let capture = PipeWireCapture::start(pw_fd, sc.node_id, PIPEWIRE_FIRST_FRAME_TIMEOUT)
            .map_err(|e| format!("{}: {e}", error_code::PIPEWIRE_FAILED))?;
        if cancel.load(Ordering::Acquire) {
            return Err(format!("{}: portal setup cancelled", error_code::PORTAL_CANCELLED));
        }

        let (raw_w, raw_h) = capture.raw_dims();
        let bounds = resolve_stream_bounds(sc.position, sc.size, raw_w, raw_h);

        // Bind GlobalShortcuts AFTER ScreenCast; degrade cleanly with a log warning if unavailable.
        if args.allow_drive {
            match GlobalStopMonitor::start(stop_tx, cancel) {
                Ok(monitor) => keep_alive.push(Box::new(monitor)),
                Err(e) if e.code == error_code::PORTAL_CANCELLED => {
                    return Err(format!("{}: {}", e.code, e.message));
                }
                Err(e) => {
                    eprintln!(
                        "warning: global stop shortcut unavailable ({e}); continuing with control.sock/UI stop and mouse takeover"
                    );
                }
            }
        }

        let input: Box<dyn InputBackend + Send> = if !args.allow_drive {
            Box::new(ReadOnlyInput)
        } else if let Some(wl) = native_wl {
            Box::new(wl)
        } else {
            Box::new(RemoteDesktopInput::new(
                sc.conn.clone(),
                sc.session_path.clone(),
                sc.node_id,
            ))
        };
        keep_alive.push(Box::new(sc));

        Ok(HostBackends {
            frame_source: Box::new(capture),
            input,
            stream_bounds: bounds,
            stop_rx,
            _keep_alive: keep_alive,
        })
    }

    #[cfg(not(feature = "pipewire"))]
    {
        let _ = (stop_tx, stop_rx, keep_alive, native_wl, need_rd);
        Err("grim zero-picker capture unavailable and compiled without 'pipewire' feature; pass --fake for headless tests".to_string())
    }
}

fn make_displays(bounds: StreamBounds, fake: bool) -> Vec<DisplayInfo> {
    vec![DisplayInfo {
        id: 1,
        origin_x: bounds.origin_x,
        origin_y: bounds.origin_y,
        logical_w: bounds.width,
        logical_h: bounds.height,
        scale: if fake { 2.0 } else { 1.0 },
    }]
}

pub fn run_daemon(args: &CliArgs) -> Result<(), String> {
    install_signal_handlers();
    let paths = ensure_runtime_paths(args.runtime_dir.as_deref())?;
    let ui_lang = detect_ui_lang();
    let mut overlay = OverlayStore::new(&args.mode);
    let caps: Vec<&str> = if args.allow_drive {
        vec!["ink", "answer_card", "hyprland_ipc", "second_cursor", "virtual_input"]
    } else {
        vec!["ink", "answer_card", "hyprland_ipc", "second_cursor"]
    };

    let mut backends: Option<HostBackends> = None;
    let mut displays: Vec<DisplayInfo> = Vec::new();
    let mut engine: Option<EngineConn> = None;
    let cancel_portal = Arc::new(AtomicBool::new(false));
    let mut setup_rx: Option<Receiver<Result<HostBackends, String>>> = None;
    let mut setup_handle: Option<thread::JoinHandle<()>> = None;

    if args.fake {
        let b = init_fake_backends(args);
        displays = make_displays(b.stream_bounds, true);
        let eng = EngineConn::connect_and_handshake(
            &paths,
            &args.mode,
            args.allow_drive,
            ui_lang,
            &displays,
            &caps,
            STARTUP_ENGINE_TIMEOUT,
        )?;
        overlay.snapshot.session_id = eng.session_id.clone();
        overlay.mark_dirty();
        backends = Some(b);
        engine = Some(eng);
    } else {
        overlay.snapshot.state = "starting".to_string();
        overlay.snapshot.label = if is_zero_picker_likely() {
            if ui_lang == "pt" {
                "Iniciando...".to_string()
            } else {
                "Starting...".to_string()
            }
        } else if ui_lang == "pt" {
            "Selecione seu monitor na tela...".to_string()
        } else {
            "Select your display...".to_string()
        };
        overlay.mark_dirty();
    }

    // Bind control.sock and flush desktop.json BEFORE starting blocking portal setup
    // so --status, --stop, and --quit respond immediately while the picker is open.
    remove_if_exists(&paths.control_sock);
    let control_listener = UnixListener::bind(&paths.control_sock)
        .map_err(|e| format!("bind {}: {e}", paths.control_sock.display()))?;
    chmod_0600(&paths.control_sock).map_err(|e| format!("chmod control.sock: {e}"))?;
    control_listener
        .set_nonblocking(true)
        .map_err(|e| e.to_string())?;
    let _ = overlay.flush(&paths.desktop_json);

    if !args.fake {
        let (tx, rx) = mpsc::channel();
        let args_bg = args.clone();
        let paths_bg = paths.clone();
        let cancel_bg = Arc::clone(&cancel_portal);
        let handle = thread::Builder::new()
            .name("tad-portal-setup".to_string())
            .spawn(move || {
                let res = init_real_backends(&args_bg, &paths_bg, &cancel_bg);
                let _ = tx.send(res);
            })
            .map_err(|e| format!("spawn portal setup thread: {e}"))?;
        setup_rx = Some(rx);
        setup_handle = Some(handle);
    }

    let mut frame_seq: u64 = 0;
    let mut last_frame_sent = Instant::now() - FRAME_POLL_INTERVAL;
    let mut expected_cursor: Option<(i32, i32)> = None;
    let mut waiter: Option<Waiter> = None;
    let mut reconnect_backoff = RECONNECT_INITIAL;
    let mut next_reconnect = Instant::now();
    let mut last_win_sig = String::new();
    let mut last_win_count: Option<usize> = None;
    let mut job_active = false;
    let mut quitting = false;
    let mut setup_error: Option<String> = None;

    while !quitting && !SIGNAL_STOP.load(Ordering::Acquire) {
        // 0. Poll async portal setup when still starting.
        if let Some(rx) = setup_rx.as_ref() {
            match rx.try_recv() {
                Ok(Ok(b)) => {
                    setup_rx = None;
                    if let Some(h) = setup_handle.take() {
                        let _ = h.join();
                    }
                    displays = make_displays(b.stream_bounds, false);
                    backends = Some(b);
                    overlay.snapshot.label.clear();
                    overlay.snapshot.state = "reconnecting".to_string();
                    overlay.mark_dirty();
                    next_reconnect = Instant::now();
                    reconnect_backoff = RECONNECT_INITIAL;
                }
                Ok(Err(err)) => {
                    if let Some(h) = setup_handle.take() {
                        let _ = h.join();
                    }
                    overlay.snapshot.last_error = err.clone();
                    setup_error = Some(err);
                    break;
                }
                Err(TryRecvError::Disconnected) => {
                    let err = "portal setup thread exited unexpectedly".to_string();
                    overlay.snapshot.last_error = err.clone();
                    setup_error = Some(err);
                    break;
                }
                Err(TryRecvError::Empty) => {}
            }
        }

        // 1. Highest priority: global emergency stop / shortcut thread death.
        if let Some(ref mut b) = backends {
            if let Ok(reason) = b.stop_rx.try_recv() {
                b.input.release_all();
                expected_cursor = None;
                job_active = false;
                if let Some(ref mut eng) = engine {
                    let _ = eng.send("emergency_stop", json!({"source": "shortcut", "detail": reason}));
                }
                overlay.snapshot.state = "idle".to_string();
                overlay.snapshot.pending_approval = None;
                overlay.snapshot.active_cursor = None;
                overlay.mark_dirty();
                finish_waiter(
                    &mut waiter,
                    ControlReply::err(
                        error_code::STOPPED,
                        "emergency stop triggered",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
            }
        }

        // 2. Physical mouse-move takeover check (Drive mode, active job, no pending approval).
        if !args.fake
            && overlay.snapshot.mode == "drive"
            && job_active
            && overlay.snapshot.pending_approval.is_none()
        {
            if let Some(ref mut b) = backends {
                if let (Some(base), Some(curr)) = (expected_cursor, query_cursorpos()) {
                    if cursor_exceeded_threshold(base, curr, args.takeover_px) {
                        b.input.release_all();
                        expected_cursor = None;
                        job_active = false;
                        if let Some(ref mut eng) = engine {
                            let _ = eng.send(
                                "emergency_stop",
                                json!({"source": "mouse_move", "detail": "cursor displaced"}),
                            );
                        }
                        overlay.set_takeover_notice(ui_lang);
                        finish_waiter(
                            &mut waiter,
                            ControlReply::err(
                                error_code::STOPPED,
                                "user moved mouse",
                                Some(overlay.snapshot.to_value()),
                            ),
                        );
                    }
                }
            }
        }

        // 3. Reconnect silently if engine disconnected (keeping PipeWire stream alive!).
        if backends.is_some() && engine.is_none() && Instant::now() >= next_reconnect {
            match EngineConn::connect_and_handshake(
                &paths,
                &overlay.snapshot.mode,
                args.allow_drive,
                ui_lang,
                &displays,
                &caps,
                Duration::from_secs(2),
            ) {
                Ok(eng) => {
                    overlay.snapshot.session_id = eng.session_id.clone();
                    overlay.snapshot.state = "idle".to_string();
                    overlay.mark_dirty();
                    engine = Some(eng);
                    reconnect_backoff = RECONNECT_INITIAL;
                }
                Err(_) => {
                    next_reconnect = Instant::now() + reconnect_backoff;
                    reconnect_backoff = (reconnect_backoff * 2).min(RECONNECT_MAX);
                }
            }
        }

        // 4. Accept non-blocking control.sock requests (even while waiting for ScreenCast picker).
        loop {
            match control_listener.accept() {
                Ok((client, _)) => {
                    let _ = client.set_read_timeout(Some(CONTROL_READ_TIMEOUT));
                    let _ = client.set_write_timeout(Some(Duration::from_secs(2)));
                    if verify_peer_uid(&client, None).is_err() {
                        let _ = send_control_reply(
                            &client,
                            &ControlReply::err(error_code::UNAUTHORIZED_PEER, "UID mismatch", None),
                        );
                        continue;
                    }
                    let req = {
                        let mut br = BufReader::new(&client);
                        match read_ndjson_line(&mut br, CONTROL_MAX_LINE_BYTES) {
                            Ok(Ok(Some(bytes))) => match decode_control_request(&bytes) {
                                Ok(r) => r,
                                Err(pe) => {
                                    let _ = send_control_reply(
                                        &client,
                                        &ControlReply::err(pe.code, pe.message, None),
                                    );
                                    continue;
                                }
                            },
                            Ok(Err(pe)) => {
                                let _ = send_control_reply(
                                    &client,
                                    &ControlReply::err(pe.code, pe.message, None),
                                );
                                continue;
                            }
                            _ => continue,
                        }
                    };

                    let is_shutdown = if let Some(ref mut b) = backends {
                        handle_control_request(
                            req,
                            client,
                            args,
                            &mut engine,
                            b,
                            &mut overlay,
                            &mut waiter,
                            &mut job_active,
                            &mut expected_cursor,
                            &mut frame_seq,
                            &mut last_frame_sent,
                        )
                    } else {
                        handle_control_request_starting(
                            req,
                            client,
                            args,
                            &cancel_portal,
                            &mut overlay,
                        )
                    };
                    if is_shutdown {
                        cancel_portal.store(true, Ordering::Release);
                        quitting = true;
                        break;
                    }
                }
                Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
        if quitting {
            break;
        }

        // 5. Drain incoming messages from brain.sock.
        let mut disconnect_reason: Option<String> = None;
        if let (Some(ref mut b), Some(ref mut eng)) = (backends.as_mut(), engine.as_mut()) {
            for _ in 0..32 {
                match eng.try_recv() {
                    Ok(Some(env)) => {
                        let handle_res = handle_engine_message(
                            env,
                            args,
                            ui_lang,
                            &paths.desktop_json,
                            eng,
                            b,
                            &mut overlay,
                            &mut waiter,
                            &mut job_active,
                            &mut expected_cursor,
                            &mut frame_seq,
                            &mut last_frame_sent,
                        );
                        if let Err(err) = handle_res {
                            disconnect_reason = Some(err);
                            break;
                        }
                    }
                    Ok(None) => break,
                    Err(err) => {
                        disconnect_reason = Some(err);
                        break;
                    }
                }
            }
        }
        if disconnect_reason.is_some() {
            if let Some(ref mut b) = backends {
                b.input.release_all();
            }
            engine = None;
            job_active = false;
            expected_cursor = None;
            overlay.set_reconnecting();
            next_reconnect = Instant::now() + RECONNECT_INITIAL;
            finish_waiter(
                &mut waiter,
                ControlReply::err(
                    error_code::ENGINE_DISCONNECTED,
                    "engine disconnected",
                    Some(overlay.snapshot.to_value()),
                ),
            );
        }

        // 6. Periodic frame polling when job is active (paused during approval prompts).
        if job_active
            && overlay.snapshot.pending_approval.is_none()
            && last_frame_sent.elapsed() >= FRAME_POLL_INTERVAL
        {
            let mut broke = false;
            if let (Some(ref b), Some(ref mut eng)) = (backends.as_ref(), engine.as_mut()) {
                match publish_frame(eng, b, args, &mut frame_seq, "poll") {
                    Ok(()) => last_frame_sent = Instant::now(),
                    Err(_) if eng.broken => broke = true,
                    Err(_) => {}
                }
            }
            if broke {
                if let Some(ref mut b) = backends {
                    b.input.release_all();
                }
                engine = None;
                job_active = false;
                expected_cursor = None;
                overlay.set_reconnecting();
                next_reconnect = Instant::now() + RECONNECT_INITIAL;
                finish_waiter(
                    &mut waiter,
                    ControlReply::err(
                        error_code::ENGINE_DISCONNECTED,
                        "engine disconnected",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
            }
        }

        // 7. Forward Hyprland metadata when changed (gracefully skipped if unavailable).
        if !args.fake && backends.is_some() && engine.is_some() {
            let win = query_activewindow();
            let count = query_window_count();
            let sig = win
                .as_ref()
                .map(|w| format!("{}|{}|{}", w.address, w.class, w.title))
                .unwrap_or_default();
            if sig != last_win_sig || count != last_win_count {
                last_win_sig = sig;
                last_win_count = count;
                let mut broke = false;
                if let (Some(ref b), Some(ref mut eng)) = (backends.as_ref(), engine.as_mut()) {
                    if eng
                        .send(
                            "host_status",
                            json!({
                                "held_keys": b.input.held_names(),
                                "cursor": query_cursorpos().map(|(x, y)| json!({"x": x, "y": y})),
                                "active_window": win,
                                "window_count": count,
                                "drive_permitted": args.allow_drive,
                            }),
                        )
                        .is_err()
                        && eng.broken
                    {
                        broke = true;
                    }
                }
                if broke {
                    engine = None;
                    job_active = false;
                    expected_cursor = None;
                    overlay.set_reconnecting();
                    next_reconnect = Instant::now() + RECONNECT_INITIAL;
                }
            }
        }

        // 8. Check --wait deadline.
        if let Some(ref w) = waiter {
            if Instant::now() >= w.deadline {
                finish_waiter(
                    &mut waiter,
                    ControlReply::err(
                        error_code::TIMEOUT,
                        "timed out waiting for job completion",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
            }
        }

        let _ = overlay.flush(&paths.desktop_json);
        thread::sleep(LOOP_TICK);
    }

    // Graceful teardown (cancel any pending portal request and give it a brief window to close).
    cancel_portal.store(true, Ordering::Release);
    if let Some(handle) = setup_handle.take() {
        let wait_until = Instant::now() + Duration::from_millis(600);
        while !handle.is_finished() && Instant::now() < wait_until {
            thread::sleep(Duration::from_millis(25));
        }
        if handle.is_finished() {
            let _ = handle.join();
        }
    }
    if let Some(ref mut b) = backends {
        b.input.release_all();
    }
    if let Some(ref mut eng) = engine {
        let _ = eng.send("close_session", json!({"reason": "shutdown"}));
    }
    finish_waiter(
        &mut waiter,
        ControlReply::err(error_code::STOPPED, "host shutting down", None),
    );
    overlay.set_stopped();
    let _ = overlay.flush(&paths.desktop_json);
    remove_if_exists(&paths.control_sock);
    match setup_error {
        Some(err) => Err(err),
        None => Ok(()),
    }
}

fn handle_control_request_starting(
    req: ControlRequest,
    client: UnixStream,
    args: &CliArgs,
    cancel_portal: &AtomicBool,
    overlay: &mut OverlayStore,
) -> bool {
    match req.op.as_str() {
        "status" => {
            let _ = send_control_reply(
                &client,
                &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0),
            );
        }
        "clear_overlay" => {
            overlay.clear_overlay();
            let _ = send_control_reply(
                &client,
                &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0),
            );
        }
        "switch_mode" => {
            let target = req.mode.unwrap_or_else(|| "guide".to_string());
            if target == "drive" && !args.allow_drive {
                let _ = send_control_reply(
                    &client,
                    &ControlReply::err(
                        error_code::DRIVE_NOT_PERMITTED,
                        "host started without --allow-drive",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
                return false;
            }
            overlay.snapshot.mode = target;
            overlay.mark_dirty();
            let _ = send_control_reply(
                &client,
                &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0),
            );
        }
        "halt" | "shutdown" => {
            cancel_portal.store(true, Ordering::Release);
            overlay.set_stopped();
            let _ = send_control_reply(
                &client,
                &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0),
            );
            return true;
        }
        "submit" | "approve" => {
            let _ = send_control_reply(
                &client,
                &ControlReply::err(
                    error_code::STOPPED,
                    "still waiting for display selection",
                    Some(overlay.snapshot.to_value()),
                ),
            );
        }
        _ => {}
    }
    false
}

#[allow(clippy::too_many_arguments)]
fn handle_control_request(
    req: ControlRequest,
    client: UnixStream,
    args: &CliArgs,
    engine: &mut Option<EngineConn>,
    backends: &mut HostBackends,
    overlay: &mut OverlayStore,
    waiter: &mut Option<Waiter>,
    job_active: &mut bool,
    expected_cursor: &mut Option<(i32, i32)>,
    frame_seq: &mut u64,
    last_frame_sent: &mut Instant,
) -> bool {
    match req.op.as_str() {
        "status" => {
            let _ = send_control_reply(
                &client,
                &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), overlay.snapshot.steps_total),
            );
        }
        "clear_overlay" => {
            overlay.clear_overlay();
            if let Some(ref mut eng) = engine {
                let _ = eng.send("ink_feedback", json!({"action": "cleared", "ids": []}));
            }
            let _ = send_control_reply(&client, &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0));
        }
        "halt" => {
            backends.input.release_all();
            *job_active = false;
            *expected_cursor = None;
            if let Some(ref mut eng) = engine {
                let _ = eng.send(
                    "emergency_stop",
                    json!({"source": "ui", "detail": req.reason.unwrap_or_default()}),
                );
            }
            overlay.snapshot.state = "idle".to_string();
            overlay.snapshot.pending_approval = None;
            overlay.snapshot.active_cursor = None;
            overlay.mark_dirty();
            finish_waiter(
                waiter,
                ControlReply::err(error_code::STOPPED, "halted", Some(overlay.snapshot.to_value())),
            );
            let _ = send_control_reply(&client, &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0));
        }
        "switch_mode" => {
            let target = req.mode.unwrap_or_else(|| "guide".to_string());
            if target == "drive" && !args.allow_drive {
                let _ = send_control_reply(
                    &client,
                    &ControlReply::err(
                        error_code::DRIVE_NOT_PERMITTED,
                        "host started without --allow-drive",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
                return false;
            }
            backends.input.release_all();
            *job_active = false;
            *expected_cursor = None;
            overlay.snapshot.mode = target.clone();
            overlay.snapshot.state = "idle".to_string();
            overlay.snapshot.pending_approval = None;
            overlay.snapshot.active_cursor = None;
            overlay.mark_dirty();
            if let Some(ref mut eng) = engine {
                let _ = eng.send("switch_mode", json!({"mode": target}));
            }
            let _ = send_control_reply(&client, &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0));
        }
        "approve" => {
            let id = req.approval_id.unwrap_or_default();
            let allow = req.allow.unwrap_or(false);
            let decision = if allow { "allow" } else { "deny" };
            overlay.snapshot.pending_approval = None;
            if allow {
                overlay.snapshot.state = "acting".to_string();
                if !args.fake {
                    *expected_cursor = query_cursorpos();
                }
            }
            overlay.mark_dirty();
            if let Some(ref mut eng) = engine {
                let _ = eng.send(
                    "approval_response",
                    json!({"approval_id": id, "decision": decision}),
                );
            }
            let _ = send_control_reply(&client, &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0));
        }
        "submit" => {
            let text = req.text.unwrap_or_default();
            let Some(ref mut eng) = engine else {
                let _ = send_control_reply(
                    &client,
                    &ControlReply::err(
                        error_code::ENGINE_DISCONNECTED,
                        "engine unavailable",
                        Some(overlay.snapshot.to_value()),
                    ),
                );
                return false;
            };
            let replace_active = req.replace_active.unwrap_or(false);
            if replace_active && !overlay.snapshot.job_id.is_empty() {
                overlay.record_replaced(overlay.snapshot.job_id.clone());
            }
            if let Err(err) = publish_frame(eng, backends, args, frame_seq, "initial") {
                if eng.broken {
                    *engine = None;
                    overlay.set_reconnecting();
                    let _ = send_control_reply(
                        &client,
                        &ControlReply::err(error_code::ENGINE_DISCONNECTED, err, None),
                    );
                    return false;
                }
            }
            *last_frame_sent = Instant::now();
            let source = req.source.unwrap_or_else(|| "cli".to_string());
            let chained = req.chained_from.unwrap_or(Value::Null);
            if eng
                .send(
                    "user_prompt",
                    json!({
                        "text": text.trim(),
                        "source": source,
                        "replace_active": replace_active,
                        "chained_from": chained,
                    }),
                )
                .is_err()
            {
                if eng.broken {
                    *engine = None;
                    overlay.set_reconnecting();
                }
                let _ = send_control_reply(
                    &client,
                    &ControlReply::err(error_code::ENGINE_DISCONNECTED, "send failed", None),
                );
                return false;
            }
            overlay.on_submit(text.trim());
            *job_active = true;
            if !args.fake {
                *expected_cursor = query_cursorpos();
            }
            if req.wait.unwrap_or(false) {
                finish_waiter(
                    waiter,
                    ControlReply::err(error_code::STOPPED, "superseded by new request", None),
                );
                *waiter = Some(Waiter {
                    stream: client,
                    deadline: Instant::now() + Duration::from_secs(args.seconds),
                    notes: Vec::new(),
                    steps_run: 0,
                });
            } else {
                let _ = send_control_reply(
                    &client,
                    &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0),
                );
            }
        }
        "shutdown" => {
            let _ = send_control_reply(&client, &ControlReply::ok(overlay.snapshot.to_value(), Vec::new(), 0));
            return true;
        }
        _ => {}
    }
    false
}

#[allow(clippy::too_many_arguments)]
fn handle_engine_message(
    env: Envelope,
    args: &CliArgs,
    ui_lang: &str,
    desktop_json: &std::path::Path,
    eng: &mut EngineConn,
    backends: &mut HostBackends,
    overlay: &mut OverlayStore,
    waiter: &mut Option<Waiter>,
    job_active: &mut bool,
    expected_cursor: &mut Option<(i32, i32)>,
    frame_seq: &mut u64,
    last_frame_sent: &mut Instant,
) -> Result<(), String> {
    match env.msg.as_str() {
        "session_ready" => {
            if let Some(sid) = env.body.get("session_id").and_then(Value::as_str) {
                eng.session_id = sid.to_string();
                overlay.snapshot.session_id = sid.to_string();
            }
            if let Some(mode) = env.body.get("mode").and_then(Value::as_str) {
                overlay.snapshot.mode = mode.to_string();
            }
            overlay.mark_dirty();
        }
        "job_state" => {
            if let Some(phase) = overlay.apply_job_state(&env.body) {
                if phase != "replaced" {
                    *job_active = false;
                    *expected_cursor = None;
                    backends.input.release_all();
                    let ok = matches!(phase.as_str(), "completed" | "asked" | "unverified");
                    let code = env.body.get("error_code").and_then(Value::as_str).unwrap_or(error_code::STOPPED);
                    let err_msg = env.body.get("error").and_then(Value::as_str).unwrap_or(&phase);
                    if let Some(w) = waiter.take() {
                        let reply = if ok {
                            ControlReply::ok(overlay.snapshot.to_value(), w.notes, w.steps_run)
                        } else {
                            ControlReply::err(code, err_msg, Some(overlay.snapshot.to_value()))
                        };
                        let _ = send_control_reply(&w.stream, &reply);
                    }
                }
            } else if env.body.get("phase").and_then(Value::as_str) == Some("started") {
                *job_active = true;
            }
        }
        "phase_hint" => {
            if let Some(label) = env.body.get("label").and_then(Value::as_str) {
                overlay.snapshot.label = label.to_string();
                overlay.mark_dirty();
            }
        }
        "request_frame" => {
            if let Err(err) = publish_frame(eng, backends, args, frame_seq, "requested") {
                if eng.broken {
                    return Err(err);
                }
            }
            *last_frame_sent = Instant::now();
        }
        "ink_update" => {
            overlay.apply_ink_update(&env.body);
        }
        "assistant_note" => {
            if let Some(text) = env.body.get("text").and_then(Value::as_str) {
                overlay.snapshot.last_say = text.to_string();
                overlay.snapshot.expects_reply = env
                    .body
                    .get("expects_reply")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                overlay.mark_dirty();
                if let Some(ref mut w) = waiter {
                    w.notes.push(text.to_string());
                }
            }
        }
        "approval_prompt" => {
            let apr = PendingApproval {
                approval_id: env.body.get("approval_id").and_then(Value::as_str).unwrap_or("").to_string(),
                job_id: env.body.get("job_id").and_then(Value::as_str).unwrap_or("").to_string(),
                step_summary: env.body.get("step_summary").and_then(Value::as_str).unwrap_or("").to_string(),
                risk_category: env.body.get("risk_category").and_then(Value::as_str).unwrap_or("").to_string(),
                expires_s: env.body.get("expires_s").and_then(Value::as_u64).unwrap_or(60) as u32,
            };
            overlay.snapshot.pending_approval = Some(apr);
            overlay.snapshot.state = "confirming".to_string();
            overlay.mark_dirty();
        }
        "action_batch" => {
            let batch: ActionBatch = match serde_json::from_value(env.body.clone()) {
                Ok(b) => b,
                Err(e) => {
                    eng.send(
                        "fault",
                        json!({"code": error_code::INVALID_PAYLOAD, "message": e.to_string(), "recoverable": true}),
                    )?;
                    return Ok(());
                }
            };
            // Defense-in-depth read-only enforcement regardless of what arrives over IPC.
            if overlay.snapshot.mode != "drive" || !args.allow_drive {
                let first_step = batch.steps.first().map(|s| s.step_id.as_str()).unwrap_or("st_0");
                eng.send(
                    "step_outcome",
                    json!({
                        "job_id": batch.job_id,
                        "batch_id": batch.batch_id,
                        "step_id": first_step,
                        "ok": false,
                        "error_code": error_code::MODE_READ_ONLY,
                        "error": "OS input rejected in read-only mode",
                        "posted_ms": now_ms(),
                        "duration_ms": 0,
                        "cursor_after": null,
                    }),
                )?;
                return Ok(());
            }
            overlay.snapshot.state = "acting".to_string();
            overlay.mark_dirty();
            let active_bounds = backends
                .frame_source
                .current_bounds()
                .unwrap_or(backends.stream_bounds);
            let stream_rect = OutputRect {
                origin_x: active_bounds.origin_x,
                origin_y: active_bounds.origin_y,
                width: active_bounds.width,
                height: active_bounds.height,
            };
            let mut prev_step_kind: Option<&str> = None;
            let fw = batch.frame_size[0].max(1) as f64;
            let fh = batch.frame_size[1].max(1) as f64;
            for step in &batch.steps {
                if let Some((px, py)) = step
                    .args
                    .get("x")
                    .and_then(Value::as_f64)
                    .zip(step.args.get("y").and_then(Value::as_f64))
                    .or_else(|| {
                        step.args
                            .get("x1")
                            .and_then(Value::as_f64)
                            .zip(step.args.get("y1").and_then(Value::as_f64))
                    })
                {
                    overlay.set_step_cursor(px / fw, py / fh, &step.kind);
                }
                let pt = ui_lang == "pt";
                let step_label = match step.kind.as_str() {
                    "click" => Some(if pt { "Clicando..." } else { "Clicking..." }),
                    "type" | "type_text" => Some(if pt { "Digitando..." } else { "Typing..." }),
                    "key_chord" => Some(if pt { "Atalho..." } else { "Shortcut..." }),
                    "scroll" => Some(if pt { "Rolando..." } else { "Scrolling..." }),
                    "open" | "launch_target" => Some(if pt { "Abrindo..." } else { "Opening..." }),
                    "drag" => Some(if pt { "Arrastando..." } else { "Dragging..." }),
                    _ => None,
                };
                if let Some(lbl) = step_label {
                    overlay.snapshot.label = lbl.to_string();
                }
                overlay.mark_dirty();
                let _ = overlay.flush(desktop_json);

                // Brief focus-settle delay after click/shortcut before typing so search bars
                // never drop leading characters.
                if !args.fake
                    && matches!(step.kind.as_str(), "type" | "type_text")
                    && matches!(prev_step_kind, Some("click" | "key_chord"))
                {
                    thread::sleep(Duration::from_millis(65));
                }
                prev_step_kind = Some(step.kind.as_str());

                let t0 = Instant::now();
                let res = backends.input.execute_step(
                    step,
                    batch.frame_size[0],
                    batch.frame_size[1],
                    stream_rect,
                );
                let dur = t0.elapsed().as_millis() as u64;
                let cursor_after = if args.fake { None } else { query_cursorpos() };
                if cursor_after.is_some() {
                    *expected_cursor = cursor_after;
                }
                match res {
                    Ok(()) => {
                        overlay.snapshot.steps_total += 1;
                        if let Some(ref mut w) = waiter {
                            w.steps_run += 1;
                        }
                        eng.send(
                            "step_outcome",
                            json!({
                                "job_id": batch.job_id,
                                "batch_id": batch.batch_id,
                                "step_id": step.step_id,
                                "ok": true,
                                "error_code": null,
                                "error": null,
                                "posted_ms": now_ms(),
                                "duration_ms": dur,
                                "cursor_after": cursor_after.map(|(x, y)| json!({"x": x, "y": y})),
                            }),
                        )?;
                    }
                    Err(err) => {
                        backends.input.release_all();
                        eng.send(
                            "step_outcome",
                            json!({
                                "job_id": batch.job_id,
                                "batch_id": batch.batch_id,
                                "step_id": step.step_id,
                                "ok": false,
                                "error_code": err.code,
                                "error": err.message,
                                "posted_ms": now_ms(),
                                "duration_ms": dur,
                                "cursor_after": cursor_after.map(|(x, y)| json!({"x": x, "y": y})),
                            }),
                        )?;
                        break;
                    }
                }
            }
            overlay.mark_dirty();
        }
        "fault" => {
            if let Some(code) = env.body.get("code").and_then(Value::as_str) {
                overlay.snapshot.error_code = code.to_string();
            }
            if let Some(msg) = env.body.get("message").and_then(Value::as_str) {
                overlay.snapshot.last_error = msg.to_string();
            }
            overlay.mark_dirty();
        }
        "pong" => {}
        _ => {}
    }
    Ok(())
}

fn publish_frame(
    eng: &mut EngineConn,
    backends: &HostBackends,
    args: &CliArgs,
    frame_seq: &mut u64,
    reason: &str,
) -> Result<(), String> {
    let encoded = backends
        .frame_source
        .encode_latest(args.max_frame_width, 65)?;
    *frame_seq += 1;
    let cursor = if args.fake {
        Some((640.0, 416.0))
    } else {
        query_cursorpos().map(|(x, y)| (x as f64, y as f64))
    };
    let active_bounds = backends
        .frame_source
        .current_bounds()
        .unwrap_or(backends.stream_bounds);
    let body = make_screen_frame_body(
        *frame_seq,
        1,
        encoded.width,
        encoded.height,
        active_bounds.width,
        active_bounds.height,
        encoded.captured_ms,
        reason,
        &encoded.jpeg,
        cursor,
    )
    .map_err(|e| e.to_string())?;
    eng.send("screen_frame", body)
}

fn send_control_reply(mut stream: &UnixStream, reply: &ControlReply) -> std::io::Result<()> {
    if let Ok(bytes) = encode_control_reply(reply) {
        stream.write_all(&bytes)?;
    }
    Ok(())
}

fn finish_waiter(waiter: &mut Option<Waiter>, reply: ControlReply) {
    if let Some(w) = waiter.take() {
        let _ = send_control_reply(&w.stream, &reply);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_arg_validation() {
        let err = parse_args(["bin", "--daemon", "--mode", "drive"].map(String::from)).unwrap_err();
        assert!(err.contains("--allow-drive"));

        let ok = parse_args(["bin", "--daemon", "--mode", "drive", "--allow-drive", "--fake"].map(String::from)).unwrap();
        assert_eq!(ok.mode, "drive");
        assert!(ok.allow_drive && ok.fake);

        let err2 = parse_args(["bin", "--stop", "--status"].map(String::from)).unwrap_err();
        assert!(err2.contains("exactly one"));
    }

    #[test]
    fn engine_conn_handles_large_nonblocking_write_and_fragmented_read() {
        use std::io::BufRead;
        let tmp = tempfile::tempdir().unwrap();
        let paths = ensure_runtime_paths(Some(&tmp.path().join("rt"))).unwrap();
        let listener = UnixListener::bind(&paths.brain_sock).unwrap();

        let prompt_text = "ei, abra \"configurações\" — ação rápida, por favor!";
        let jpeg_payload = vec![0xABu8; 270_000]; // > 360 KiB base64, spans multiple AF_UNIX buffers
        let expected_b64_len = (jpeg_payload.len() / 3) * 4;

        let peer = thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
            stream.set_write_timeout(Some(Duration::from_secs(5))).unwrap();
            let mut w = stream.try_clone().unwrap();
            let mut r = BufReader::new(stream);

            let mut line = String::new();
            r.read_line(&mut line).unwrap();
            let open: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(open["msg"], "open_session");

            let ready = json!({
                "v": 1,
                "msg": "session_ready",
                "id": "e_1",
                "ts": 100,
                "sid": "sess_big",
                "body": {"session_id": "sess_big", "mode": "answer"},
            });
            let mut ready_wire = serde_json::to_vec(&ready).unwrap();
            ready_wire.push(b'\n');
            w.write_all(&ready_wire).unwrap();

            // Delay briefly so the client's large non-blocking write hits WouldBlock / POLLOUT.
            thread::sleep(Duration::from_millis(80));

            line.clear();
            let n1 = r.read_line(&mut line).unwrap();
            assert!(n1 > 300_000);
            let frame_env: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(frame_env["msg"], "screen_frame");
            assert_eq!(
                frame_env["body"]["data_b64"].as_str().unwrap().len(),
                expected_b64_len
            );

            line.clear();
            r.read_line(&mut line).unwrap();
            let prompt_env: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(prompt_env["msg"], "user_prompt");
            assert_eq!(prompt_env["body"]["text"], prompt_text);

            // Send back a large fragmented message so try_recv() crosses WouldBlock mid-line.
            let big_note = json!({
                "v": 1,
                "msg": "assistant_note",
                "id": "e_2",
                "ts": 101,
                "sid": "sess_big",
                "body": {"text": "x".repeat(90_000) + " — \"ok\", pronto!"},
            });
            let mut note_wire = serde_json::to_vec(&big_note).unwrap();
            note_wire.push(b'\n');
            for chunk in note_wire.chunks(7_000) {
                w.write_all(chunk).unwrap();
                w.flush().unwrap();
                thread::sleep(Duration::from_millis(5));
            }
        });

        let displays = make_displays(
            StreamBounds {
                origin_x: 0.0,
                origin_y: 0.0,
                width: 1280.0,
                height: 832.0,
            },
            true,
        );
        let mut eng = EngineConn::connect_and_handshake(
            &paths,
            "answer",
            false,
            "pt",
            &displays,
            &["answer_card"],
            Duration::from_secs(3),
        )
        .unwrap();

        let body = make_screen_frame_body(
            1,
            1,
            1280,
            832,
            1280.0,
            832.0,
            1000,
            "initial",
            &jpeg_payload,
            Some((10.0, 20.0)),
        )
        .unwrap();
        eng.send("screen_frame", body).unwrap();
        eng.send(
            "user_prompt",
            json!({
                "text": prompt_text,
                "source": "handsfree",
                "replace_active": false,
                "chained_from": null,
            }),
        )
        .unwrap();

        let deadline = Instant::now() + Duration::from_secs(5);
        let mut got_note = None;
        while Instant::now() < deadline {
            if let Some(env) = eng.try_recv().unwrap() {
                got_note = Some(env);
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        let note = got_note.expect("timed out receiving fragmented assistant_note");
        assert_eq!(note.msg, "assistant_note");
        assert!(note.body["text"]
            .as_str()
            .unwrap()
            .ends_with(" — \"ok\", pronto!"));
        peer.join().unwrap();
    }

    #[test]
    fn parse_config_language_handles_quotes_comments_and_sections() {
        assert_eq!(parse_config_language("language = \"pt-BR\"\n"), Some("pt"));
        assert_eq!(
            parse_config_language("# comment\nprovider = \"agy:\"\nlanguage = 'en-US' # inline\n"),
            Some("en")
        );
        assert_eq!(
            parse_config_language("[voice]\nlanguage = \"pt-BR\"\n"),
            None
        );
        assert_eq!(parse_config_language("provider = \"agy:\"\n"), None);
        assert_eq!(parse_config_language("language = \"fr-FR\"\n"), None);
    }
}
