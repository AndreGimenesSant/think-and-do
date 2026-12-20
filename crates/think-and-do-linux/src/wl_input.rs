//! Pure-Rust Wayland wire protocol client for `zxdg_output_v1`,
//! `zwlr_virtual_pointer_manager_v1`, `zwp_virtual_keyboard_manager_v1`, and `launch_target`.

use crate::keymap::{
    create_unlinked_keymap_fd, KeymapState, KEY_LEFTSHIFT, MOD_SHIFT,
};
use crate::protocol::{error_code, ActionStep, MAX_SLEEP_MS, MAX_TYPE_TEXT_CHARS};
use std::collections::{HashMap, VecDeque};
use std::env;
use std::io::{self, ErrorKind};
use std::os::unix::io::{AsRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

pub const POINTER_EXTENT: u32 = 65_535;
pub const BTN_LEFT: u32 = 0x110;
pub const BTN_RIGHT: u32 = 0x111;
pub const BTN_MIDDLE: u32 = 0x112;
pub const MAX_SCROLL_DETENTS: i32 = 100;
const WHEEL_FIXED_PER_DETENT: i32 = 15 * 256; // 24.8 fixed-point 15.0
const ORIGIN_MATCH_TOLERANCE_PX: f64 = 1.5;

const WL_DISPLAY_ID: u32 = 1;
const WL_DISPLAY_SYNC: u16 = 0;
const WL_DISPLAY_GET_REGISTRY: u16 = 1;
const WL_DISPLAY_ERROR: u16 = 0;
const WL_DISPLAY_DELETE_ID: u16 = 1;
const WL_CALLBACK_DONE: u16 = 0;
const WL_REGISTRY_BIND: u16 = 0;
const WL_REGISTRY_GLOBAL: u16 = 0;

const XDG_OUT_MGR_GET_OUTPUT: u16 = 1;
const XDG_OUT_LOGICAL_POS: u16 = 0;
const XDG_OUT_LOGICAL_SIZE: u16 = 1;

const VP_MGR_CREATE: u16 = 0;
const VP_MOTION_ABSOLUTE: u16 = 1;
const VP_BUTTON: u16 = 2;
const VP_AXIS: u16 = 3;
const VP_FRAME: u16 = 4;
const VP_AXIS_SOURCE: u16 = 5;
const VP_AXIS_DISCRETE: u16 = 7;
const VP_DESTROY: u16 = 8;

const VK_MGR_CREATE: u16 = 0;
const VK_KEYMAP: u16 = 0;
const VK_KEY: u16 = 1;
const VK_MODIFIERS: u16 = 2;
const VK_DESTROY: u16 = 3;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct OutputRect {
    pub origin_x: f64,
    pub origin_y: f64,
    pub width: f64,
    pub height: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct InputError {
    pub code: &'static str,
    pub message: String,
}

impl InputError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for InputError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for InputError {}

/// Unified backend interface across native Wayland virtual input, RemoteDesktop fallback,
/// read-only rejector, and `--fake` headless testing.
pub trait InputBackend {
    fn execute_step(
        &mut self,
        step: &ActionStep,
        frame_w: u32,
        frame_h: u32,
        stream: OutputRect,
    ) -> Result<(), InputError>;

    fn release_all(&mut self);

    fn held_names(&self) -> Vec<String>;
}

/// Strictly refuses every input step in `guide` and `answer` modes.
pub struct ReadOnlyInput;

impl InputBackend for ReadOnlyInput {
    fn execute_step(
        &mut self,
        _step: &ActionStep,
        _frame_w: u32,
        _frame_h: u32,
        _stream: OutputRect,
    ) -> Result<(), InputError> {
        Err(InputError::new(
            error_code::MODE_READ_ONLY,
            "OS input is disabled in read-only mode",
        ))
    }

    fn release_all(&mut self) {}

    fn held_names(&self) -> Vec<String> {
        Vec::new()
    }
}

/// Deterministic in-memory input recorder for `--fake` daemon tests.
#[derive(Default)]
pub struct FakeInput {
    pub recorded_steps: Vec<String>,
    pub release_count: usize,
    pub held: Vec<String>,
}

impl InputBackend for FakeInput {
    fn execute_step(
        &mut self,
        step: &ActionStep,
        _frame_w: u32,
        _frame_h: u32,
        _stream: OutputRect,
    ) -> Result<(), InputError> {
        self.recorded_steps.push(step.kind.clone());
        match step.kind.as_str() {
            "button_hold" => {
                if let Some(b) = step.args.get("button").and_then(|v| v.as_str()) {
                    self.held.push(format!("mouse:{b}"));
                }
            }
            "button_release" => {
                if let Some(b) = step.args.get("button").and_then(|v| v.as_str()) {
                    let target = format!("mouse:{b}");
                    self.held.retain(|h| h != &target);
                }
            }
            "key_hold" => {
                if let Some(k) = step.args.get("key").and_then(|v| v.as_str()) {
                    self.held.push(k.to_string());
                }
            }
            "key_release" => {
                if let Some(k) = step.args.get("key").and_then(|v| v.as_str()) {
                    if k.eq_ignore_ascii_case("all") {
                        self.held.clear();
                    } else {
                        self.held.retain(|h| h != k);
                    }
                }
            }
            "release_all" => self.release_all(),
            _ => {}
        }
        Ok(())
    }

    fn release_all(&mut self) {
        self.release_count += 1;
        self.held.clear();
    }

    fn held_names(&self) -> Vec<String> {
        self.held.clone()
    }
}

/// Map encoded frame pixel `(x, y)` to Wayland absolute extent `[0..=65535]`.
/// Single-monitor HiDPI invariant and multi-monitor bounding-box aware.
pub fn map_pointer_to_extent(
    x: f64,
    y: f64,
    frame_w: u32,
    frame_h: u32,
    stream: OutputRect,
    outputs: &[OutputRect],
) -> (u32, u32) {
    let fw = frame_w.max(1) as f64;
    let fh = frame_h.max(1) as f64;
    let u = (x / fw).clamp(0.0, 1.0);
    let v = (y / fh).clamp(0.0, 1.0);

    if outputs.len() >= 2 {
        if let Some((min_x, min_y, total_w, total_h)) = desktop_bounding_box(outputs) {
            if let Some(matched) = outputs.iter().find(|o| {
                (o.origin_x - stream.origin_x).abs() <= ORIGIN_MATCH_TOLERANCE_PX
                    && (o.origin_y - stream.origin_y).abs() <= ORIGIN_MATCH_TOLERANCE_PX
            }) {
                let abs_x = matched.origin_x + u * matched.width;
                let abs_y = matched.origin_y + v * matched.height;
                let nx = ((abs_x - min_x) / total_w).clamp(0.0, 1.0);
                let ny = ((abs_y - min_y) / total_h).clamp(0.0, 1.0);
                return (
                    (nx * POINTER_EXTENT as f64).round() as u32,
                    (ny * POINTER_EXTENT as f64).round() as u32,
                );
            }
        }
    }

    // Single-monitor HiDPI invariance: normalized directly within the captured stream.
    (
        (u * POINTER_EXTENT as f64).round() as u32,
        (v * POINTER_EXTENT as f64).round() as u32,
    )
}

fn desktop_bounding_box(outputs: &[OutputRect]) -> Option<(f64, f64, f64, f64)> {
    let mut min_x = f64::INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    for o in outputs {
        if o.width <= 0.0 || o.height <= 0.0 {
            continue;
        }
        min_x = min_x.min(o.origin_x);
        min_y = min_y.min(o.origin_y);
        max_x = max_x.max(o.origin_x + o.width);
        max_y = max_y.max(o.origin_y + o.height);
    }
    let w = max_x - min_x;
    let h = max_y - min_y;
    if w.is_finite() && h.is_finite() && w > 0.0 && h > 0.0 {
        Some((min_x, min_y, w, h))
    } else {
        None
    }
}

pub fn button_code(name: &str) -> Result<u32, InputError> {
    match name.trim().to_ascii_lowercase().as_str() {
        "left" => Ok(BTN_LEFT),
        "right" => Ok(BTN_RIGHT),
        "middle" => Ok(BTN_MIDDLE),
        other => Err(InputError::new(
            error_code::INVALID_PAYLOAD,
            format!("unknown mouse button '{other}'"),
        )),
    }
}

/// Validate and launch a URL, local path, or app alias without invoking `sh -c`.
pub fn launch_target(target: &str) -> Result<(), InputError> {
    let trimmed = target.trim();
    if trimmed.is_empty() || trimmed.chars().count() > 200 {
        return Err(InputError::new(
            error_code::INVALID_PAYLOAD,
            "launch_target must be 1..=200 characters",
        ));
    }
    if trimmed.chars().any(|c| c.is_control()) {
        return Err(InputError::new(
            error_code::INVALID_PAYLOAD,
            "launch_target contains control characters",
        ));
    }

    let lower = trimmed.to_ascii_lowercase();
    if lower.starts_with("http://") || lower.starts_with("https://") || lower.starts_with("mailto:")
    {
        return spawn_detached("xdg-open", &[trimmed]);
    }
    if trimmed == "~" || trimmed.starts_with("~/") || trimmed.starts_with('/') {
        let expanded = expand_tilde(trimmed);
        return spawn_detached("xdg-open", &[&expanded]);
    }
    if lower.contains(':') {
        return Err(InputError::new(
            error_code::INVALID_PAYLOAD,
            "unsupported URI scheme in launch_target",
        ));
    }
    if trimmed.chars().any(|c| c.is_whitespace() || ";|&`<>\"'$".contains(c)) {
        return Err(InputError::new(
            error_code::INVALID_PAYLOAD,
            "unsafe characters in launch_target",
        ));
    }

    let candidates: &[&str] = match lower.as_str() {
        "browser" | "chromium" => &["omarchy-launch-browser", "chromium", "xdg-open"],
        "terminal" => &["xdg-terminal-exec", "ghostty", "kitty", "foot", "alacritty"],
        "files" | "file-manager" => &["nautilus", "thunar", "xdg-open"],
        _ => &[],
    };
    for &bin in candidates {
        if command_exists(bin) {
            return if bin == "xdg-open" {
                spawn_detached(bin, &[trimmed])
            } else {
                spawn_detached(bin, &[])
            };
        }
    }

    if command_exists(trimmed) {
        return spawn_detached(trimmed, &[]);
    }
    if command_exists("gtk-launch") && spawn_detached("gtk-launch", &[trimmed]).is_ok() {
        return Ok(());
    }
    if trimmed.contains('.') {
        let url = format!("https://{trimmed}");
        return spawn_detached("xdg-open", &[&url]);
    }
    Err(InputError::new(
        error_code::INPUT_FAILED,
        format!("unable to launch target '{trimmed}'"),
    ))
}

fn expand_tilde(path: &str) -> String {
    if path == "~" {
        return env::var("HOME").unwrap_or_else(|_| "~".to_string());
    }
    if let Some(rest) = path.strip_prefix("~/") {
        if let Ok(home) = env::var("HOME") {
            return format!("{home}/{rest}");
        }
    }
    path.to_string()
}

fn command_exists(name: &str) -> bool {
    if name.contains('/') {
        return Path::new(name).is_file();
    }
    if let Ok(paths) = env::var("PATH") {
        for dir in env::split_paths(&paths) {
            if dir.as_os_str().is_empty() {
                continue;
            }
            if dir.join(name).is_file() {
                return true;
            }
        }
    }
    false
}

fn spawn_detached(program: &str, args: &[&str]) -> Result<(), InputError> {
    Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|e| InputError::new(error_code::INPUT_FAILED, format!("spawn {program}: {e}")))
}

/// Pure-Rust Wayland wire message encoder helpers.
#[derive(Default)]
struct WlMsg {
    buf: Vec<u8>,
}

impl WlMsg {
    fn begin(obj: u32, opcode: u16) -> Self {
        let mut buf = Vec::with_capacity(32);
        buf.extend_from_slice(&obj.to_ne_bytes());
        buf.extend_from_slice(&(opcode as u32).to_ne_bytes());
        Self { buf }
    }

    fn u32(mut self, v: u32) -> Self {
        self.buf.extend_from_slice(&v.to_ne_bytes());
        self
    }

    fn i32(mut self, v: i32) -> Self {
        self.buf.extend_from_slice(&v.to_ne_bytes());
        self
    }

    fn str(mut self, s: &str) -> Self {
        let bytes = s.as_bytes();
        let len = (bytes.len() + 1) as u32;
        self.buf.extend_from_slice(&len.to_ne_bytes());
        self.buf.extend_from_slice(bytes);
        self.buf.push(0);
        while self.buf.len() % 4 != 0 {
            self.buf.push(0);
        }
        self
    }

    fn finish(mut self) -> Vec<u8> {
        let size = (self.buf.len() as u32) << 16;
        let opcode = u32::from_ne_bytes(self.buf[4..8].try_into().unwrap()) & 0xFFFF;
        self.buf[4..8].copy_from_slice(&(size | opcode).to_ne_bytes());
        self.buf
    }
}

#[derive(Debug, Clone)]
struct GlobalInfo {
    name: u32,
    interface: String,
    version: u32,
}

#[derive(Debug)]
struct WlEvent {
    obj: u32,
    opcode: u16,
    payload: Vec<u8>,
}

pub struct WaylandVirtualInput {
    stream: UnixStream,
    runtime_dir: PathBuf,
    next_id: u32,
    recv_buf: VecDeque<u8>,
    vptr_id: u32,
    vkbd_id: u32,
    outputs: Vec<OutputRect>,
    xdg_outputs: HashMap<u32, OutputRect>,
    keymap: KeymapState,
    held_buttons: Vec<u32>,
    held_keys_order: Vec<u32>,
    start_instant: Instant,
    key_pace: Duration,
}

impl WaylandVirtualInput {
    /// Connect to `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` and bind virtual pointer + keyboard.
    pub fn connect(runtime_dir: &Path) -> Result<Self, InputError> {
        let display = env::var("WAYLAND_DISPLAY").unwrap_or_else(|_| "wayland-0".to_string());
        let xdg = env::var("XDG_RUNTIME_DIR").map_err(|_| {
            InputError::new(
                error_code::WAYLAND_DISCONNECTED,
                "XDG_RUNTIME_DIR is unset for Wayland connection",
            )
        })?;
        let sock_path = if Path::new(&display).is_absolute() {
            PathBuf::from(&display)
        } else {
            Path::new(&xdg).join(&display)
        };
        let stream = UnixStream::connect(&sock_path).map_err(|e| {
            InputError::new(
                error_code::WAYLAND_DISCONNECTED,
                format!("connect {}: {e}", sock_path.display()),
            )
        })?;
        stream
            .set_read_timeout(Some(Duration::from_secs(2)))
            .map_err(|e| InputError::new(error_code::WAYLAND_DISCONNECTED, e.to_string()))?;
        stream
            .set_write_timeout(Some(Duration::from_secs(2)))
            .map_err(|e| InputError::new(error_code::WAYLAND_DISCONNECTED, e.to_string()))?;

        let mut this = Self {
            stream,
            runtime_dir: runtime_dir.to_path_buf(),
            next_id: 2,
            recv_buf: VecDeque::new(),
            vptr_id: 0,
            vkbd_id: 0,
            outputs: Vec::new(),
            xdg_outputs: HashMap::new(),
            keymap: KeymapState::new(),
            held_buttons: Vec::new(),
            held_keys_order: Vec::new(),
            start_instant: Instant::now(),
            key_pace: Duration::from_millis(3),
        };
        this.init_globals()?;
        Ok(this)
    }

    fn alloc_id(&mut self) -> u32 {
        let id = self.next_id;
        self.next_id += 1;
        id
    }

    fn time_ms(&self) -> u32 {
        self.start_instant.elapsed().as_millis() as u32
    }

    fn send_raw(&self, bytes: &[u8], fd: Option<RawFd>) -> Result<(), InputError> {
        let sock_fd = self.stream.as_raw_fd();
        let iov = libc::iovec {
            iov_base: bytes.as_ptr() as *mut libc::c_void,
            iov_len: bytes.len(),
        };
        let mut cmsg_buf = [0u8; 64];
        let mut hdr: libc::msghdr = unsafe { std::mem::zeroed() };
        hdr.msg_iov = &iov as *const libc::iovec as *mut libc::iovec;
        hdr.msg_iovlen = 1;

        if let Some(send_fd) = fd {
            let space = unsafe { libc::CMSG_SPACE(std::mem::size_of::<RawFd>() as u32) } as usize;
            hdr.msg_control = cmsg_buf.as_mut_ptr().cast();
            hdr.msg_controllen = space;
            unsafe {
                let cmsg = libc::CMSG_FIRSTHDR(&hdr);
                (*cmsg).cmsg_level = libc::SOL_SOCKET;
                (*cmsg).cmsg_type = libc::SCM_RIGHTS;
                (*cmsg).cmsg_len = libc::CMSG_LEN(std::mem::size_of::<RawFd>() as u32) as usize;
                std::ptr::copy_nonoverlapping(
                    &send_fd as *const RawFd as *const u8,
                    libc::CMSG_DATA(cmsg),
                    std::mem::size_of::<RawFd>(),
                );
            }
        }

        let rc = unsafe { libc::sendmsg(sock_fd, &hdr, 0) };
        if rc < 0 || (rc as usize) != bytes.len() {
            return Err(InputError::new(
                error_code::WAYLAND_DISCONNECTED,
                format!("wayland sendmsg failed: {}", io::Error::last_os_error()),
            ));
        }
        Ok(())
    }

    fn recv_event(&mut self) -> Result<WlEvent, InputError> {
        loop {
            if self.recv_buf.len() >= 8 {
                let mut hdr = [0u8; 8];
                for (i, b) in self.recv_buf.iter().take(8).enumerate() {
                    hdr[i] = *b;
                }
                let obj = u32::from_ne_bytes(hdr[0..4].try_into().unwrap());
                let size_op = u32::from_ne_bytes(hdr[4..8].try_into().unwrap());
                let size = (size_op >> 16) as usize;
                let opcode = (size_op & 0xFFFF) as u16;
                if size < 8 {
                    return Err(InputError::new(
                        error_code::WAYLAND_DISCONNECTED,
                        "invalid wayland message size",
                    ));
                }
                if self.recv_buf.len() >= size {
                    self.recv_buf.drain(0..8);
                    let payload: Vec<u8> = self.recv_buf.drain(0..(size - 8)).collect();
                    return Ok(WlEvent {
                        obj,
                        opcode,
                        payload,
                    });
                }
            }
            let mut tmp = [0u8; 4096];
            let n = unsafe {
                libc::recv(
                    self.stream.as_raw_fd(),
                    tmp.as_mut_ptr().cast(),
                    tmp.len(),
                    0,
                )
            };
            if n < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == ErrorKind::Interrupted {
                    continue;
                }
                return Err(InputError::new(
                    error_code::WAYLAND_DISCONNECTED,
                    format!("wayland recv failed: {err}"),
                ));
            }
            if n == 0 {
                return Err(InputError::new(
                    error_code::WAYLAND_DISCONNECTED,
                    "wayland socket closed",
                ));
            }
            self.recv_buf.extend(&tmp[..n as usize]);
        }
    }

    fn roundtrip(&mut self, mut on_event: impl FnMut(&WlEvent)) -> Result<(), InputError> {
        let cb_id = self.alloc_id();
        let msg = WlMsg::begin(WL_DISPLAY_ID, WL_DISPLAY_SYNC)
            .u32(cb_id)
            .finish();
        self.send_raw(&msg, None)?;
        loop {
            let ev = self.recv_event()?;
            if ev.obj == WL_DISPLAY_ID && ev.opcode == WL_DISPLAY_ERROR {
                let err_msg = read_wl_str(&ev.payload, 8).unwrap_or_default();
                return Err(InputError::new(
                    error_code::WAYLAND_DISCONNECTED,
                    format!("wayland protocol error: {err_msg}"),
                ));
            }
            if ev.obj == WL_DISPLAY_ID && ev.opcode == WL_DISPLAY_DELETE_ID {
                continue;
            }
            if ev.obj == cb_id && ev.opcode == WL_CALLBACK_DONE {
                return Ok(());
            }
            on_event(&ev);
        }
    }

    fn init_globals(&mut self) -> Result<(), InputError> {
        let reg_id = self.alloc_id();
        let req = WlMsg::begin(WL_DISPLAY_ID, WL_DISPLAY_GET_REGISTRY)
            .u32(reg_id)
            .finish();
        self.send_raw(&req, None)?;

        let mut globals = Vec::<GlobalInfo>::new();
        self.roundtrip(|ev| {
            if ev.obj == reg_id && ev.opcode == WL_REGISTRY_GLOBAL && ev.payload.len() >= 12 {
                let name = u32::from_ne_bytes(ev.payload[0..4].try_into().unwrap());
                if let Some((iface, off)) = read_wl_str_with_end(&ev.payload, 4) {
                    if ev.payload.len() >= off + 4 {
                        let ver = u32::from_ne_bytes(ev.payload[off..off + 4].try_into().unwrap());
                        globals.push(GlobalInfo {
                            name,
                            interface: iface,
                            version: ver,
                        });
                    }
                }
            }
        })?;

        let seat = globals
            .iter()
            .find(|g| g.interface == "wl_seat")
            .ok_or_else(|| InputError::new(error_code::INPUT_FAILED, "wl_seat not advertised"))?;
        let vptr_mgr = globals
            .iter()
            .find(|g| g.interface == "zwlr_virtual_pointer_manager_v1")
            .ok_or_else(|| {
                InputError::new(
                    error_code::INPUT_FAILED,
                    "zwlr_virtual_pointer_manager_v1 not advertised",
                )
            })?;
        let vkbd_mgr = globals
            .iter()
            .find(|g| g.interface == "zwp_virtual_keyboard_manager_v1")
            .ok_or_else(|| {
                InputError::new(
                    error_code::INPUT_FAILED,
                    "zwp_virtual_keyboard_manager_v1 not advertised",
                )
            })?;

        let seat_id = self.bind_global(reg_id, seat, 1)?;
        let vptr_mgr_id = self.bind_global(reg_id, vptr_mgr, 2)?;
        let vkbd_mgr_id = self.bind_global(reg_id, vkbd_mgr, 1)?;

        // Optional xdg_output discovery for multi-monitor absolute mapping.
        if let Some(xdg_mgr) = globals
            .iter()
            .find(|g| g.interface == "zxdg_output_manager_v1")
        {
            let xdg_mgr_id = self.bind_global(reg_id, xdg_mgr, 3)?;
            let mut xdg_ids = Vec::new();
            for out in globals.iter().filter(|g| g.interface == "wl_output") {
                if let Ok(out_id) = self.bind_global(reg_id, out, 2) {
                    let xdg_id = self.alloc_id();
                    let m = WlMsg::begin(xdg_mgr_id, XDG_OUT_MGR_GET_OUTPUT)
                        .u32(xdg_id)
                        .u32(out_id)
                        .finish();
                    if self.send_raw(&m, None).is_ok() {
                        xdg_ids.push(xdg_id);
                    }
                }
            }
            let mut map: HashMap<u32, OutputRect> = HashMap::new();
            let _ = self.roundtrip(|ev| {
                if xdg_ids.contains(&ev.obj) && ev.payload.len() >= 8 {
                    let a = i32::from_ne_bytes(ev.payload[0..4].try_into().unwrap()) as f64;
                    let b = i32::from_ne_bytes(ev.payload[4..8].try_into().unwrap()) as f64;
                    let entry = map.entry(ev.obj).or_insert(OutputRect {
                        origin_x: 0.0,
                        origin_y: 0.0,
                        width: 0.0,
                        height: 0.0,
                    });
                    if ev.opcode == XDG_OUT_LOGICAL_POS {
                        entry.origin_x = a;
                        entry.origin_y = b;
                    } else if ev.opcode == XDG_OUT_LOGICAL_SIZE {
                        entry.width = a;
                        entry.height = b;
                    }
                }
            });
            self.outputs = map.values().copied().filter(|o| o.width > 0.0 && o.height > 0.0).collect();
            self.xdg_outputs = map;
        }

        self.vptr_id = self.alloc_id();
        let cp = WlMsg::begin(vptr_mgr_id, VP_MGR_CREATE)
            .u32(seat_id)
            .u32(self.vptr_id)
            .finish();
        self.send_raw(&cp, None)?;

        self.vkbd_id = self.alloc_id();
        let ck = WlMsg::begin(vkbd_mgr_id, VK_MGR_CREATE)
            .u32(seat_id)
            .u32(self.vkbd_id)
            .finish();
        self.send_raw(&ck, None)?;

        self.upload_keymap()?;
        Ok(())
    }

    fn bind_global(&mut self, reg_id: u32, g: &GlobalInfo, max_ver: u32) -> Result<u32, InputError> {
        let id = self.alloc_id();
        let ver = g.version.min(max_ver);
        let msg = WlMsg::begin(reg_id, WL_REGISTRY_BIND)
            .u32(g.name)
            .str(&g.interface)
            .u32(ver)
            .u32(id)
            .finish();
        self.send_raw(&msg, None)?;
        Ok(id)
    }

    fn upload_keymap(&mut self) -> Result<(), InputError> {
        let bytes = self.keymap.render_xkb_v1();
        let (owned_fd, size): (OwnedFd, usize) =
            create_unlinked_keymap_fd(&self.runtime_dir, &bytes)
                .map_err(|e| InputError::new(error_code::INPUT_FAILED, format!("keymap fd: {e}")))?;
        let msg = WlMsg::begin(self.vkbd_id, VK_KEYMAP)
            .u32(1) // XKB_V1
            .u32(size as u32)
            .finish();
        self.send_raw(&msg, Some(owned_fd.as_raw_fd()))?;
        drop(owned_fd);

        // Re-send depressed modifiers because keymap upload resets compositor XKB state.
        self.send_modifiers(self.keymap.held_mod_mask())?;
        let _ = self.roundtrip(|_| {});
        thread::sleep(Duration::from_millis(25));
        Ok(())
    }

    fn send_modifiers(&self, depressed: u32) -> Result<(), InputError> {
        let msg = WlMsg::begin(self.vkbd_id, VK_MODIFIERS)
            .u32(depressed)
            .u32(0)
            .u32(0)
            .u32(0)
            .finish();
        self.send_raw(&msg, None)
    }

    fn send_key_state(&mut self, evdev: u32, pressed: bool, keysym: u32) -> Result<(), InputError> {
        let msg = WlMsg::begin(self.vkbd_id, VK_KEY)
            .u32(self.time_ms())
            .u32(evdev)
            .u32(if pressed { 1 } else { 0 })
            .finish();
        self.send_raw(&msg, None)?;
        if pressed {
            self.keymap.record_press(evdev, keysym);
            if !self.held_keys_order.contains(&evdev) {
                self.held_keys_order.push(evdev);
            }
        } else {
            self.keymap.record_release(evdev);
            self.held_keys_order.retain(|&k| k != evdev);
        }
        self.send_modifiers(self.keymap.held_mod_mask())?;
        Ok(())
    }

    fn pointer_motion(&mut self, x: f64, y: f64, fw: u32, fh: u32, stream: OutputRect) -> Result<(), InputError> {
        let (ax, ay) = map_pointer_to_extent(x, y, fw, fh, stream, &self.outputs);
        let msg = WlMsg::begin(self.vptr_id, VP_MOTION_ABSOLUTE)
            .u32(self.time_ms())
            .u32(ax)
            .u32(ay)
            .u32(POINTER_EXTENT)
            .u32(POINTER_EXTENT)
            .finish();
        self.send_raw(&msg, None)?;
        self.pointer_frame()
    }

    fn pointer_frame(&self) -> Result<(), InputError> {
        let msg = WlMsg::begin(self.vptr_id, VP_FRAME).finish();
        self.send_raw(&msg, None)
    }

    fn pointer_button(&mut self, btn: u32, pressed: bool) -> Result<(), InputError> {
        let msg = WlMsg::begin(self.vptr_id, VP_BUTTON)
            .u32(self.time_ms())
            .u32(btn)
            .u32(if pressed { 1 } else { 0 })
            .finish();
        self.send_raw(&msg, None)?;
        self.pointer_frame()?;
        if pressed {
            if !self.held_buttons.contains(&btn) {
                self.held_buttons.push(btn);
            }
        } else {
            self.held_buttons.retain(|&b| b != btn);
        }
        Ok(())
    }

    fn pointer_scroll(&mut self, dx: i32, dy: i32) -> Result<(), InputError> {
        let src = WlMsg::begin(self.vptr_id, VP_AXIS_SOURCE).u32(0).finish();
        self.send_raw(&src, None)?;
        let clamped_dx = dx.clamp(-MAX_SCROLL_DETENTS, MAX_SCROLL_DETENTS);
        let clamped_dy = dy.clamp(-MAX_SCROLL_DETENTS, MAX_SCROLL_DETENTS);
        if clamped_dy != 0 {
            let m = WlMsg::begin(self.vptr_id, VP_AXIS_DISCRETE)
                .u32(self.time_ms())
                .u32(0)
                .i32(clamped_dy * WHEEL_FIXED_PER_DETENT)
                .i32(clamped_dy)
                .finish();
            self.send_raw(&m, None)?;
            let a = WlMsg::begin(self.vptr_id, VP_AXIS)
                .u32(self.time_ms())
                .u32(0)
                .i32(clamped_dy * WHEEL_FIXED_PER_DETENT)
                .finish();
            self.send_raw(&a, None)?;
        }
        if clamped_dx != 0 {
            let m = WlMsg::begin(self.vptr_id, VP_AXIS_DISCRETE)
                .u32(self.time_ms())
                .u32(1)
                .i32(clamped_dx * WHEEL_FIXED_PER_DETENT)
                .i32(clamped_dx)
                .finish();
            self.send_raw(&m, None)?;
            let a = WlMsg::begin(self.vptr_id, VP_AXIS)
                .u32(self.time_ms())
                .u32(1)
                .i32(clamped_dx * WHEEL_FIXED_PER_DETENT)
                .finish();
            self.send_raw(&a, None)?;
        }
        self.pointer_frame()
    }
}

impl InputBackend for WaylandVirtualInput {
    fn execute_step(
        &mut self,
        step: &ActionStep,
        fw: u32,
        fh: u32,
        stream: OutputRect,
    ) -> Result<(), InputError> {
        let num = |k: &str| -> Result<f64, InputError> {
            step.args
                .get(k)
                .and_then(|v| v.as_f64())
                .filter(|v| v.is_finite())
                .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, format!("missing '{k}'")))
        };

        match step.kind.as_str() {
            "move" => {
                self.pointer_motion(num("x")?, num("y")?, fw, fh, stream)?;
                let _ = self.roundtrip(|_| {});
                Ok(())
            }
            "click" => {
                let x = num("x")?;
                let y = num("y")?;
                let btn_name = step
                    .args
                    .get("button")
                    .and_then(|v| v.as_str())
                    .unwrap_or("left");
                let btn = button_code(btn_name)?;
                let count = step
                    .args
                    .get("count")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(1)
                    .clamp(1, 3);
                self.pointer_motion(x, y, fw, fh, stream)?;
                let _ = self.roundtrip(|_| {});
                thread::sleep(Duration::from_millis(15));
                for _ in 0..count {
                    self.pointer_button(btn, true)?;
                    let _ = self.roundtrip(|_| {});
                    thread::sleep(Duration::from_millis(15));
                    self.pointer_button(btn, false)?;
                    let _ = self.roundtrip(|_| {});
                    thread::sleep(Duration::from_millis(40));
                }
                Ok(())
            }
            "drag" => {
                let (x1, y1, x2, y2) = (num("x1")?, num("y1")?, num("x2")?, num("y2")?);
                self.pointer_motion(x1, y1, fw, fh, stream)?;
                let _ = self.roundtrip(|_| {});
                thread::sleep(Duration::from_millis(15));
                self.pointer_button(BTN_LEFT, true)?;
                let _ = self.roundtrip(|_| {});
                let steps = 8usize;
                for i in 1..=steps {
                    let t = i as f64 / steps as f64;
                    self.pointer_motion(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, fw, fh, stream)?;
                    thread::sleep(Duration::from_millis(10));
                }
                self.pointer_button(BTN_LEFT, false)?;
                let _ = self.roundtrip(|_| {});
                Ok(())
            }
            "scroll" => {
                let x = num("x")?;
                let y = num("y")?;
                let dx = step.args.get("dx").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let dy = step.args.get("dy").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                self.pointer_motion(x, y, fw, fh, stream)?;
                let _ = self.roundtrip(|_| {});
                self.pointer_scroll(dx, dy)?;
                let _ = self.roundtrip(|_| {});
                Ok(())
            }
            "button_hold" => {
                let btn_name = step
                    .args
                    .get("button")
                    .and_then(|v| v.as_str())
                    .unwrap_or("left");
                self.pointer_button(button_code(btn_name)?, true)
            }
            "button_release" => {
                let btn_name = step
                    .args
                    .get("button")
                    .and_then(|v| v.as_str())
                    .unwrap_or("left");
                self.pointer_button(button_code(btn_name)?, false)
            }
            "key_chord" => {
                let arr = step
                    .args
                    .get("keys")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing keys"))?;
                let mut resolved = Vec::with_capacity(arr.len());
                let mut dirty = false;
                for item in arr {
                    let name = item.as_str().ok_or_else(|| {
                        InputError::new(error_code::INVALID_PAYLOAD, "key entry must be string")
                    })?;
                    let rk = self
                        .keymap
                        .resolve_named(name)
                        .map_err(|m| InputError::new(error_code::INVALID_PAYLOAD, m))?;
                    dirty |= rk.keymap_dirty;
                    resolved.push(rk);
                }
                if dirty {
                    self.upload_keymap()?;
                }
                let mut pushed = Vec::new();
                for rk in resolved {
                    if rk.needs_shift && !self.keymap.is_held(KEY_LEFTSHIFT) {
                        self.send_key_state(KEY_LEFTSHIFT, true, 0)?;
                        pushed.push(KEY_LEFTSHIFT);
                    }
                    self.send_key_state(rk.evdev, true, 0)?;
                    pushed.push(rk.evdev);
                    thread::sleep(self.key_pace);
                }
                for ev in pushed.into_iter().rev() {
                    self.send_key_state(ev, false, 0)?;
                    thread::sleep(self.key_pace);
                }
                let _ = self.roundtrip(|_| {});
                Ok(())
            }
            "key_hold" => {
                let name = step
                    .args
                    .get("key")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing key"))?;
                let rk = self
                    .keymap
                    .resolve_named(name)
                    .map_err(|m| InputError::new(error_code::INVALID_PAYLOAD, m))?;
                if rk.keymap_dirty {
                    self.upload_keymap()?;
                }
                self.send_key_state(rk.evdev, true, 0)
            }
            "key_release" => {
                let name = step
                    .args
                    .get("key")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing key"))?;
                if name.eq_ignore_ascii_case("all") {
                    self.release_all();
                    return Ok(());
                }
                let rk = self
                    .keymap
                    .resolve_named(name)
                    .map_err(|m| InputError::new(error_code::INVALID_PAYLOAD, m))?;
                self.send_key_state(rk.evdev, false, 0)
            }
            "type_text" => {
                let text = step
                    .args
                    .get("text")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing text"))?;
                if text.chars().count() > MAX_TYPE_TEXT_CHARS {
                    return Err(InputError::new(
                        error_code::INVALID_PAYLOAD,
                        "type_text exceeds max length",
                    ));
                }
                for ch in text.chars() {
                    let rk = self
                        .keymap
                        .resolve_char(ch)
                        .map_err(|m| InputError::new(error_code::INVALID_PAYLOAD, m))?;
                    if rk.keymap_dirty {
                        self.upload_keymap()?;
                    }
                    if rk.needs_shift {
                        self.send_key_state(KEY_LEFTSHIFT, true, 0)?;
                        let _ = self.send_modifiers(self.keymap.held_mod_mask() | MOD_SHIFT);
                    }
                    self.send_key_state(rk.evdev, true, crate::keymap::unicode_to_keysym(ch))?;
                    thread::sleep(self.key_pace);
                    self.send_key_state(rk.evdev, false, 0)?;
                    if rk.needs_shift {
                        self.send_key_state(KEY_LEFTSHIFT, false, 0)?;
                    }
                    thread::sleep(self.key_pace);
                }
                let _ = self.roundtrip(|_| {});
                Ok(())
            }
            "sleep" => {
                let ms = step.args.get("ms").and_then(|v| v.as_u64()).unwrap_or(0).min(MAX_SLEEP_MS);
                thread::sleep(Duration::from_millis(ms));
                Ok(())
            }
            "launch_target" => {
                let target = step
                    .args
                    .get("target")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing target"))?;
                launch_target(target)
            }
            "release_all" => {
                self.release_all();
                Ok(())
            }
            other => Err(InputError::new(
                error_code::INVALID_PAYLOAD,
                format!("unsupported step kind '{other}'"),
            )),
        }
    }

    fn release_all(&mut self) {
        let buttons: Vec<u32> = self.held_buttons.drain(..).rev().collect();
        for btn in buttons {
            let msg = WlMsg::begin(self.vptr_id, VP_BUTTON)
                .u32(self.time_ms())
                .u32(btn)
                .u32(0)
                .finish();
            let _ = self.send_raw(&msg, None);
        }
        let _ = self.pointer_frame();

        let keys: Vec<u32> = self.held_keys_order.drain(..).rev().collect();
        for key in keys {
            let msg = WlMsg::begin(self.vkbd_id, VK_KEY)
                .u32(self.time_ms())
                .u32(key)
                .u32(0)
                .finish();
            let _ = self.send_raw(&msg, None);
        }
        self.keymap.clear_held();
        let _ = self.send_modifiers(0);
    }

    fn held_names(&self) -> Vec<String> {
        let mut names = Vec::new();
        for &b in &self.held_buttons {
            names.push(format!("mouse:0x{b:x}"));
        }
        for &k in &self.held_keys_order {
            names.push(format!("key:{k}"));
        }
        names
    }
}

impl Drop for WaylandVirtualInput {
    fn drop(&mut self) {
        self.release_all();
        if self.vptr_id != 0 {
            let _ = self.send_raw(&WlMsg::begin(self.vptr_id, VP_DESTROY).finish(), None);
        }
        if self.vkbd_id != 0 {
            let _ = self.send_raw(&WlMsg::begin(self.vkbd_id, VK_DESTROY).finish(), None);
        }
    }
}

fn read_wl_str(payload: &[u8], offset: usize) -> Option<String> {
    read_wl_str_with_end(payload, offset).map(|(s, _)| s)
}

fn read_wl_str_with_end(payload: &[u8], offset: usize) -> Option<(String, usize)> {
    if payload.len() < offset + 4 {
        return None;
    }
    let len = u32::from_ne_bytes(payload[offset..offset + 4].try_into().ok()?) as usize;
    if len == 0 || payload.len() < offset + 4 + len {
        return None;
    }
    let raw = &payload[offset + 4..offset + 4 + len - 1];
    let s = String::from_utf8(raw.to_vec()).ok()?;
    let padded = (len + 3) & !3;
    Some((s, offset + 4 + padded))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn single_monitor_hidpi_mapping() {
        let logical = OutputRect {
            origin_x: 0.0,
            origin_y: 0.0,
            width: 1280.0,
            height: 832.0,
        };
        let physical = OutputRect {
            origin_x: 0.0,
            origin_y: 0.0,
            width: 2560.0,
            height: 1664.0,
        };
        let p1 = map_pointer_to_extent(640.0, 416.0, 1280, 832, logical, &[logical]);
        let p2 = map_pointer_to_extent(640.0, 416.0, 1280, 832, physical, &[logical]);
        assert_eq!(p1, p2);
        assert_eq!(p1, (32_768, 32_768));
    }

    #[test]
    fn multi_monitor_mapping_and_clamping() {
        let left = OutputRect {
            origin_x: 0.0,
            origin_y: 0.0,
            width: 1280.0,
            height: 800.0,
        };
        let right = OutputRect {
            origin_x: 1280.0,
            origin_y: 0.0,
            width: 1280.0,
            height: 800.0,
        };
        let p_mid_right =
            map_pointer_to_extent(640.0, 400.0, 1280, 800, right, &[left, right]);
        assert!((p_mid_right.0 as i32 - 49_151).abs() <= 2);
        assert!((p_mid_right.1 as i32 - 32_768).abs() <= 2);

        let clamped = map_pointer_to_extent(-50.0, 9999.0, 1280, 800, left, &[left]);
        assert_eq!(clamped, (0, POINTER_EXTENT));
    }

    #[test]
    fn launch_target_rejects_bad_schemes_and_control_chars() {
        assert!(launch_target("").is_err());
        assert!(launch_target("javascript:alert(1)").is_err());
        assert!(launch_target("file:///etc/passwd").is_err());
        assert!(launch_target("chromium;id").is_err());
        assert!(launch_target("ok\nline").is_err());
    }

    #[test]
    fn read_only_backend_rejects_action() {
        let mut ro = ReadOnlyInput;
        let step = ActionStep {
            step_id: "s1".to_string(),
            kind: "click".to_string(),
            args: HashMap::new(),
        };
        let rect = OutputRect {
            origin_x: 0.0,
            origin_y: 0.0,
            width: 1280.0,
            height: 832.0,
        };
        let err = ro.execute_step(&step, 1280, 832, rect).unwrap_err();
        assert_eq!(err.code, error_code::MODE_READ_ONLY);
    }
}
