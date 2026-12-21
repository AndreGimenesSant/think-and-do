//! XDG Desktop Portal integration: `ScreenCast`, `RemoteDesktop` fallback, and `GlobalShortcuts`.

use crate::hyprland::{is_hyprland_session, query_bindings_lua, query_binds};
use crate::keymap::{unicode_to_keysym, KeymapState};
use crate::portal_rules::{
    load_restore_token_from, make_request_path, parse_portal_response, portal_response_error,
    remove_restore_token_at, restore_token_path, save_restore_token_to,
    verify_stop_trigger_with_lua, DEFAULT_APP_ID, PORTAL_CALL_TIMEOUT, PORTAL_PICKER_TIMEOUT,
    STOP_SHORTCUT_ID,
};
use crate::protocol::{error_code, ActionStep, MAX_SLEEP_MS, MAX_TYPE_TEXT_CHARS};
use crate::wl_input::{button_code, launch_target, map_pointer_to_extent, InputBackend, InputError, OutputRect};
use std::collections::HashMap;
use std::env;
use std::os::unix::io::OwnedFd;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};
use zbus::blocking::{Connection, MessageIterator, Proxy};
use zbus::zvariant::{ObjectPath, OwnedFd as ZOwnedFd, OwnedObjectPath, OwnedValue, Value};
use zbus::MatchRule;

static TOKEN_SEQ: AtomicU64 = AtomicU64::new(1);

const PORTAL_DEST: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
const SCREENCAST_IFACE: &str = "org.freedesktop.portal.ScreenCast";
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
const REMOTE_DESKTOP_IFACE: &str = "org.freedesktop.portal.RemoteDesktop";
const GLOBAL_SHORTCUTS_IFACE: &str = "org.freedesktop.portal.GlobalShortcuts";
const REQUEST_IFACE: &str = "org.freedesktop.portal.Request";
const REGISTRY_IFACE: &str = "org.freedesktop.host.portal.Registry";

#[derive(Debug, Clone)]
pub struct PortalError {
    pub code: &'static str,
    pub message: String,
}

impl PortalError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for PortalError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for PortalError {}

#[derive(Debug)]
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub struct ScreenCastSession {
    pub conn: Connection,
    pub session_path: OwnedObjectPath,
    pub pw_fd: OwnedFd,
    pub node_id: u32,
    pub position: Option<(i32, i32)>,
    pub size: Option<(i32, i32)>,
}

const PORTAL_POLL_INTERVAL: Duration = Duration::from_millis(50);

struct SessionGuard<'a> {
    conn: &'a Connection,
    path: Option<OwnedObjectPath>,
}

impl<'a> SessionGuard<'a> {
    fn new(conn: &'a Connection, path: OwnedObjectPath) -> Self {
        Self {
            conn,
            path: Some(path),
        }
    }

    fn path(&self) -> &OwnedObjectPath {
        self.path.as_ref().expect("session path already taken")
    }

    fn disarm(mut self) -> OwnedObjectPath {
        self.path.take().expect("session path already taken")
    }
}

impl Drop for SessionGuard<'_> {
    fn drop(&mut self) {
        if let Some(ref path) = self.path {
            close_portal_session(self.conn, path);
        }
    }
}

fn close_portal_request(conn: &Connection, req_path: &str) {
    if let Ok(proxy) = Proxy::new(conn, PORTAL_DEST, req_path, REQUEST_IFACE) {
        let _: Result<(), _> = proxy.call("Close", &());
    }
}

fn close_portal_session(conn: &Connection, session_path: &OwnedObjectPath) {
    if let Ok(proxy) = Proxy::new(
        conn,
        PORTAL_DEST,
        session_path.as_ref(),
        "org.freedesktop.portal.Session",
    ) {
        let _: Result<(), _> = proxy.call("Close", &());
    }
}

impl Drop for ScreenCastSession {
    fn drop(&mut self) {
        close_portal_session(&self.conn, &self.session_path);
    }
}

fn next_token(prefix: &str) -> String {
    let seq = TOKEN_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("tad_{prefix}_{}_{seq}", std::process::id())
}

fn app_id() -> String {
    env::var("THINK_AND_DO_APP_ID")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| DEFAULT_APP_ID.to_string())
}

fn subscribe_response(conn: &Connection, req_path: &str) -> Result<MessageIterator, PortalError> {
    let rule = MatchRule::builder()
        .msg_type(zbus::message::Type::Signal)
        .interface(REQUEST_IFACE)
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?
        .member("Response")
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?
        .path(req_path)
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?
        .build();
    MessageIterator::for_match_rule(rule, conn, Some(8))
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, format!("match rule: {e}")))
}

fn wait_response(
    conn: &Connection,
    req_path: &str,
    mut iter: MessageIterator,
    timeout: Duration,
    cancel: &AtomicBool,
) -> Result<HashMap<String, OwnedValue>, PortalError> {
    if cancel.load(Ordering::Acquire) {
        close_portal_request(conn, req_path);
        return Err(PortalError::new(
            error_code::PORTAL_CANCELLED,
            "portal request cancelled",
        ));
    }

    let (tx, rx) = mpsc::sync_channel(1);
    let _ = thread::Builder::new()
        .name("tad-portal-wait".to_string())
        .spawn(move || {
            let _ = tx.send(iter.next());
        });

    let deadline = Instant::now() + timeout;
    loop {
        if cancel.load(Ordering::Acquire) {
            close_portal_request(conn, req_path);
            return Err(PortalError::new(
                error_code::PORTAL_CANCELLED,
                "portal request cancelled",
            ));
        }
        let now = Instant::now();
        if now >= deadline {
            close_portal_request(conn, req_path);
            return Err(PortalError::new(
                error_code::PORTAL_CANCELLED,
                "portal response timed out",
            ));
        }
        let wait_step = (deadline - now).min(PORTAL_POLL_INTERVAL);
        match rx.recv_timeout(wait_step) {
            Ok(Some(Ok(msg))) => {
                let (code, results): (u32, HashMap<String, OwnedValue>) = msg
                    .body()
                    .deserialize()
                    .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?;
                let parsed = parse_portal_response(code);
                if let Some((err_code, err_msg)) = portal_response_error(parsed) {
                    return Err(PortalError::new(err_code, err_msg));
                }
                return Ok(results);
            }
            Ok(Some(Err(e))) => {
                return Err(PortalError::new(
                    error_code::PIPEWIRE_FAILED,
                    format!("D-Bus signal error: {e}"),
                ));
            }
            Ok(None) => {
                return Err(PortalError::new(
                    error_code::PIPEWIRE_FAILED,
                    "D-Bus signal stream closed before portal response",
                ));
            }
            Err(RecvTimeoutError::Timeout) => continue,
            Err(RecvTimeoutError::Disconnected) => {
                return Err(PortalError::new(
                    error_code::PIPEWIRE_FAILED,
                    "portal response waiter exited unexpectedly",
                ));
            }
        }
    }
}

fn check_cancelled(cancel: &AtomicBool) -> Result<(), PortalError> {
    if cancel.load(Ordering::Acquire) {
        return Err(PortalError::new(
            error_code::PORTAL_CANCELLED,
            "portal setup cancelled",
        ));
    }
    Ok(())
}

fn register_app_best_effort(conn: &Connection, id: &str) {
    if let Ok(proxy) = Proxy::new(conn, PORTAL_DEST, PORTAL_PATH, REGISTRY_IFACE) {
        let opts: HashMap<&str, Value<'_>> = HashMap::new();
        let _: Result<(), _> = proxy.call("Register", &(id, opts));
    }
}

/// Acquire a ScreenCast session (optionally paired with RemoteDesktop fallback input).
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub fn open_screencast(
    want_remote_desktop: bool,
    cancel: &AtomicBool,
) -> Result<ScreenCastSession, PortalError> {
    check_cancelled(cancel)?;
    let conn = Connection::session()
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, format!("D-Bus session: {e}")))?;
    let unique = conn
        .unique_name()
        .ok_or_else(|| PortalError::new(error_code::PIPEWIRE_FAILED, "missing D-Bus unique name"))?
        .to_string();

    let id = app_id();
    register_app_best_effort(&conn, &id);
    check_cancelled(cancel)?;

    let sc_proxy = Proxy::new(&conn, PORTAL_DEST, PORTAL_PATH, SCREENCAST_IFACE)
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?;
    let rd_proxy = if want_remote_desktop {
        Some(
            Proxy::new(&conn, PORTAL_DEST, PORTAL_PATH, REMOTE_DESKTOP_IFACE)
                .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?,
        )
    } else {
        None
    };

    // 1. CreateSession (subscribe BEFORE calling to avoid losing fast responses).
    let create_tok = next_token("cs");
    let sess_tok = next_token("sess");
    let create_path = make_request_path(&unique, &create_tok);
    let iter = subscribe_response(&conn, &create_path)?;
    let mut opts: HashMap<&str, Value<'_>> = HashMap::new();
    opts.insert("handle_token", Value::from(create_tok.as_str()));
    opts.insert("session_handle_token", Value::from(sess_tok.as_str()));
    let create_proxy = rd_proxy.as_ref().unwrap_or(&sc_proxy);
    let _: OwnedObjectPath = create_proxy
        .call("CreateSession", &(opts,))
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, format!("CreateSession: {e}")))?;
    let res = wait_response(&conn, &create_path, iter, PORTAL_CALL_TIMEOUT, cancel)?;
    let session_str: String = res
        .get("session_handle")
        .and_then(|v| String::try_from(v.clone()).ok())
        .ok_or_else(|| {
            PortalError::new(error_code::PIPEWIRE_FAILED, "missing session_handle in reply")
        })?;
    let session_path: OwnedObjectPath = ObjectPath::try_from(session_str)
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, e.to_string()))?
        .into();
    let session_guard = SessionGuard::new(&conn, session_path);

    // 2. If RemoteDesktop fallback requested, SelectDevices(keyboard | pointer = 3).
    if let Some(rd) = &rd_proxy {
        check_cancelled(cancel)?;
        let dev_tok = next_token("sd");
        let dev_path = make_request_path(&unique, &dev_tok);
        let dev_iter = subscribe_response(&conn, &dev_path)?;
        let mut dev_opts: HashMap<&str, Value<'_>> = HashMap::new();
        dev_opts.insert("handle_token", Value::from(dev_tok.as_str()));
        dev_opts.insert("types", Value::from(3u32)); // keyboard(1) | pointer(2)
        let _: OwnedObjectPath = rd
            .call("SelectDevices", &(session_guard.path().as_ref(), dev_opts))
            .map_err(|e| {
                PortalError::new(error_code::PIPEWIRE_FAILED, format!("SelectDevices: {e}"))
            })?;
        wait_response(&conn, &dev_path, dev_iter, PORTAL_CALL_TIMEOUT, cancel)?;
    }

    // 3. SelectSources (monitor = 1, multiple = false, cursor_mode = 2 embedded, persist_mode = 2,
    // plus saved restore_token when available so the compositor skips re-prompting the picker).
    check_cancelled(cancel)?;
    let tok_path = restore_token_path();
    let saved_token = tok_path.as_ref().and_then(|p| load_restore_token_from(p));
    let mut used_token = false;
    if saved_token.is_some() {
        eprintln!("screencast: reusing saved restore_token");
    }
    if let Some(ref tok) = saved_token {
        match select_sources(&conn, &unique, &sc_proxy, session_guard.path(), true, Some(tok), cancel) {
            Ok(()) => used_token = true,
            Err(err) if err.code == error_code::PORTAL_CANCELLED => return Err(err),
            Err(_) => {
                if let Some(ref p) = tok_path {
                    remove_restore_token_at(p);
                }
                if let Err(err) =
                    select_sources(&conn, &unique, &sc_proxy, session_guard.path(), true, None, cancel)
                {
                    if err.code == error_code::PORTAL_CANCELLED {
                        return Err(err);
                    }
                    select_sources(&conn, &unique, &sc_proxy, session_guard.path(), false, None, cancel)?;
                }
            }
        }
    } else if let Err(err) =
        select_sources(&conn, &unique, &sc_proxy, session_guard.path(), true, None, cancel)
    {
        if err.code == error_code::PORTAL_CANCELLED {
            return Err(err);
        }
        select_sources(&conn, &unique, &sc_proxy, session_guard.path(), false, None, cancel)?;
    }

    // 4. Start (120 s picker timeout, cancellable every 50 ms).
    // If a stale restore_token fails Start without user cancellation, drop it and retry once.
    check_cancelled(cancel)?;
    let start_res = match start_portal_session(
        &conn,
        &unique,
        rd_proxy.as_ref().unwrap_or(&sc_proxy),
        session_guard.path(),
        cancel,
    ) {
        Ok(res) => res,
        Err(err) if used_token && err.code != error_code::PORTAL_CANCELLED => {
            if let Some(ref p) = tok_path {
                remove_restore_token_at(p);
            }
            eprintln!("screencast: saved restore_token rejected; retrying with picker");
            select_sources(&conn, &unique, &sc_proxy, session_guard.path(), true, None, cancel)?;
            start_portal_session(
                &conn,
                &unique,
                rd_proxy.as_ref().unwrap_or(&sc_proxy),
                session_guard.path(),
                cancel,
            )?
        }
        Err(err) => return Err(err),
    };

    if let (Some(ref p), Some(new_tok)) = (
        &tok_path,
        start_res
            .get("restore_token")
            .and_then(|v| String::try_from(v.clone()).ok())
            .filter(|s| !s.trim().is_empty()),
    ) {
        match save_restore_token_to(p, &new_tok) {
            Ok(()) => {
                if saved_token.as_deref() != Some(new_tok.trim()) {
                    eprintln!("screencast: saved restore_token for automatic reconnect");
                }
            }
            Err(e) => eprintln!("screencast: failed to save restore_token: {e}"),
        }
    }

    let (node_id, position, size) = extract_first_stream(&start_res)?;

    // 5. OpenPipeWireRemote.
    check_cancelled(cancel)?;
    let empty_opts: HashMap<&str, Value<'_>> = HashMap::new();
    let pw_fd: ZOwnedFd = sc_proxy
        .call("OpenPipeWireRemote", &(session_guard.path().as_ref(), empty_opts))
        .map_err(|e| {
            PortalError::new(error_code::PIPEWIRE_FAILED, format!("OpenPipeWireRemote: {e}"))
        })?;

    Ok(ScreenCastSession {
        conn: conn.clone(),
        session_path: session_guard.disarm(),
        pw_fd: OwnedFd::from(pw_fd),
        node_id,
        position,
        size,
    })
}

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
fn start_portal_session(
    conn: &Connection,
    unique: &str,
    start_proxy: &Proxy<'_>,
    session_path: &OwnedObjectPath,
    cancel: &AtomicBool,
) -> Result<HashMap<String, OwnedValue>, PortalError> {
    let start_tok = next_token("st");
    let start_path = make_request_path(unique, &start_tok);
    let start_iter = subscribe_response(conn, &start_path)?;
    let mut start_opts: HashMap<&str, Value<'_>> = HashMap::new();
    start_opts.insert("handle_token", Value::from(start_tok.as_str()));
    let _: OwnedObjectPath = start_proxy
        .call("Start", &(session_path.as_ref(), "", start_opts))
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, format!("Start: {e}")))?;
    wait_response(conn, &start_path, start_iter, PORTAL_PICKER_TIMEOUT, cancel)
}

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
fn select_sources(
    conn: &Connection,
    unique: &str,
    sc_proxy: &Proxy<'_>,
    session_path: &OwnedObjectPath,
    with_optional_opts: bool,
    restore_token: Option<&str>,
    cancel: &AtomicBool,
) -> Result<(), PortalError> {
    let tok = next_token("ss");
    let path = make_request_path(unique, &tok);
    let iter = subscribe_response(conn, &path)?;
    let mut opts: HashMap<&str, Value<'_>> = HashMap::new();
    opts.insert("handle_token", Value::from(tok.as_str()));
    opts.insert("types", Value::from(1u32)); // monitor
    opts.insert("multiple", Value::from(false));
    if with_optional_opts {
        opts.insert("cursor_mode", Value::from(2u32)); // embedded
        opts.insert("persist_mode", Value::from(2u32)); // persist until revoked
        if let Some(rt) = restore_token {
            opts.insert("restore_token", Value::from(rt));
        }
    }
    let _: OwnedObjectPath = sc_proxy
        .call("SelectSources", &(session_path.as_ref(), opts))
        .map_err(|e| PortalError::new(error_code::PIPEWIRE_FAILED, format!("SelectSources: {e}")))?;
    wait_response(conn, &path, iter, PORTAL_CALL_TIMEOUT, cancel)?;
    Ok(())
}

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
fn extract_first_stream(
    results: &HashMap<String, OwnedValue>,
) -> Result<(u32, Option<(i32, i32)>, Option<(i32, i32)>), PortalError> {
    let streams_val = results
        .get("streams")
        .ok_or_else(|| PortalError::new(error_code::PIPEWIRE_FAILED, "portal returned no streams"))?;
    let streams: Vec<(u32, HashMap<String, OwnedValue>)> =
        Vec::try_from(streams_val.clone()).map_err(|e| {
            PortalError::new(error_code::PIPEWIRE_FAILED, format!("parse streams: {e}"))
        })?;
    let (node_id, props) = streams
        .into_iter()
        .next()
        .ok_or_else(|| PortalError::new(error_code::PIPEWIRE_FAILED, "empty streams array"))?;

    let pos = props.get("position").and_then(|v| {
        let pair: (i32, i32) = <(i32, i32)>::try_from(v.clone()).ok()?;
        Some(pair)
    });
    let size = props.get("size").and_then(|v| {
        let pair: (i32, i32) = <(i32, i32)>::try_from(v.clone()).ok()?;
        Some(pair)
    });
    Ok((node_id, pos, size))
}

/// Emergency-stop shortcut monitor thread handle (triggers stop if thread dies unexpectedly).
pub struct GlobalStopMonitor {
    conn: Connection,
    session_path: OwnedObjectPath,
    shutdown: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

struct ThreadDeathStopGuard {
    shutdown: Arc<AtomicBool>,
    stop_tx: Sender<String>,
}

impl Drop for ThreadDeathStopGuard {
    fn drop(&mut self) {
        if !self.shutdown.load(Ordering::Acquire) {
            let _ = self
                .stop_tx
                .send("global_shortcut_monitor_exited".to_string());
        }
    }
}

impl GlobalStopMonitor {
    pub fn start(stop_tx: Sender<String>, cancel: &AtomicBool) -> Result<Self, PortalError> {
        check_cancelled(cancel)?;
        let conn = Connection::session().map_err(|e| {
            PortalError::new(error_code::STOP_SHORTCUT_MISSING, format!("D-Bus: {e}"))
        })?;
        let unique = conn
            .unique_name()
            .ok_or_else(|| {
                PortalError::new(error_code::STOP_SHORTCUT_MISSING, "missing D-Bus unique name")
            })?
            .to_string();

        let id = app_id();
        register_app_best_effort(&conn, &id);
        check_cancelled(cancel)?;

        let gs_proxy = Proxy::new(&conn, PORTAL_DEST, PORTAL_PATH, GLOBAL_SHORTCUTS_IFACE)
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?;

        // CreateSession (subscribe BEFORE calling).
        let cs_tok = next_token("gscs");
        let sess_tok = next_token("gssess");
        let cs_path = make_request_path(&unique, &cs_tok);
        let cs_iter = subscribe_response(&conn, &cs_path)?;
        let mut cs_opts: HashMap<&str, Value<'_>> = HashMap::new();
        cs_opts.insert("handle_token", Value::from(cs_tok.as_str()));
        cs_opts.insert("session_handle_token", Value::from(sess_tok.as_str()));
        let _: OwnedObjectPath = gs_proxy
            .call("CreateSession", &(cs_opts,))
            .map_err(|e| {
                PortalError::new(
                    error_code::STOP_SHORTCUT_MISSING,
                    format!("GlobalShortcuts CreateSession: {e}"),
                )
            })?;
        let cs_res = wait_response(&conn, &cs_path, cs_iter, PORTAL_CALL_TIMEOUT, cancel)?;
        let session_str: String = cs_res
            .get("session_handle")
            .and_then(|v| String::try_from(v.clone()).ok())
            .ok_or_else(|| {
                PortalError::new(
                    error_code::STOP_SHORTCUT_MISSING,
                    "missing GlobalShortcuts session_handle",
                )
            })?;
        let session_path: OwnedObjectPath = ObjectPath::try_from(session_str)
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?
            .into();
        let session_guard = SessionGuard::new(&conn, session_path);

        // Subscribe to Activated BEFORE BindShortcuts.
        let act_rule = MatchRule::builder()
            .msg_type(zbus::message::Type::Signal)
            .interface(GLOBAL_SHORTCUTS_IFACE)
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?
            .member("Activated")
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?
            .build();
        let mut act_iter = MessageIterator::for_match_rule(act_rule, &conn, Some(16))
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?;

        // BindShortcuts (subscribe BEFORE calling).
        check_cancelled(cancel)?;
        let bind_tok = next_token("gsbind");
        let bind_path = make_request_path(&unique, &bind_tok);
        let bind_iter = subscribe_response(&conn, &bind_path)?;
        let mut sc_props: HashMap<&str, Value<'_>> = HashMap::new();
        sc_props.insert("description", Value::from("Stop Think and Do"));
        sc_props.insert("preferred_trigger", Value::from("SUPER+SHIFT+Escape"));
        let shortcuts: Vec<(&str, HashMap<&str, Value<'_>>)> =
            vec![(STOP_SHORTCUT_ID, sc_props)];
        let mut bind_opts: HashMap<&str, Value<'_>> = HashMap::new();
        bind_opts.insert("handle_token", Value::from(bind_tok.as_str()));
        let _: OwnedObjectPath = gs_proxy
            .call(
                "BindShortcuts",
                &(session_guard.path().as_ref(), shortcuts, "", bind_opts),
            )
            .map_err(|e| {
                PortalError::new(
                    error_code::STOP_SHORTCUT_MISSING,
                    format!("BindShortcuts: {e}"),
                )
            })?;
        let bind_res = wait_response(&conn, &bind_path, bind_iter, Duration::from_secs(15), cancel)?;
        let trigger_desc = extract_trigger_description(&bind_res, STOP_SHORTCUT_ID);
        let on_hypr = is_hyprland_session();
        let binds_out = if on_hypr { query_binds() } else { None };
        let lua_out = if on_hypr { query_bindings_lua() } else { None };
        verify_stop_trigger_with_lua(
            &trigger_desc,
            on_hypr,
            binds_out.as_deref(),
            lua_out.as_deref(),
            &id,
            STOP_SHORTCUT_ID,
        )
        .map_err(|msg| PortalError::new(error_code::STOP_SHORTCUT_MISSING, msg))?;

        let shutdown = Arc::new(AtomicBool::new(false));
        let shutdown_bg = Arc::clone(&shutdown);
        let session_path_owned = session_guard.disarm();
        let expected_session = session_path_owned.to_string();

        let handle = thread::Builder::new()
            .name("tad-global-stop".to_string())
            .spawn(move || {
                let _guard = ThreadDeathStopGuard {
                    shutdown: shutdown_bg.clone(),
                    stop_tx: stop_tx.clone(),
                };
                while !shutdown_bg.load(Ordering::Acquire) {
                    match act_iter.next() {
                        Some(Ok(msg)) => {
                            if let Ok((s_path, sc_id, _ts, _opts)) =
                                msg.body().deserialize::<(OwnedObjectPath, String, u64, HashMap<String, OwnedValue>)>()
                            {
                                if s_path.as_str() == expected_session && sc_id == STOP_SHORTCUT_ID {
                                    let _ = stop_tx.send("shortcut".to_string());
                                }
                            }
                        }
                        Some(Err(_)) | None => break,
                    }
                }
            })
            .map_err(|e| PortalError::new(error_code::STOP_SHORTCUT_MISSING, e.to_string()))?;

        Ok(Self {
            conn: conn.clone(),
            session_path: session_path_owned,
            shutdown,
            handle: Some(handle),
        })
    }
}

impl Drop for GlobalStopMonitor {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::Release);
        close_portal_session(&self.conn, &self.session_path);
        let _ = self.handle.take();
    }
}

fn extract_trigger_description(results: &HashMap<String, OwnedValue>, target_id: &str) -> String {
    let Some(val) = results.get("shortcuts") else {
        return String::new();
    };
    let Ok(list) = Vec::<(String, HashMap<String, OwnedValue>)>::try_from(val.clone()) else {
        return String::new();
    };
    for (id, props) in list {
        if id == target_id {
            if let Some(desc) = props
                .get("trigger_description")
                .and_then(|v| String::try_from(v.clone()).ok())
            {
                return desc;
            }
        }
    }
    String::new()
}

/// Fallback `org.freedesktop.portal.RemoteDesktop` input backend.
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub struct RemoteDesktopInput {
    conn: Connection,
    session_path: OwnedObjectPath,
    node_id: u32,
    keymap: KeymapState,
    held_buttons: Vec<i32>,
    held_keysyms: Vec<i32>,
}

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
impl RemoteDesktopInput {
    pub fn new(conn: Connection, session_path: OwnedObjectPath, node_id: u32) -> Self {
        Self {
            conn,
            session_path,
            node_id,
            keymap: KeymapState::new(),
            held_buttons: Vec::new(),
            held_keysyms: Vec::new(),
        }
    }

fn make_rd_proxy(conn: &Connection) -> Result<Proxy<'_>, InputError> {
    Proxy::new(conn, PORTAL_DEST, PORTAL_PATH, REMOTE_DESKTOP_IFACE)
        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))
}
}

impl InputBackend for RemoteDesktopInput {
    fn execute_step(
        &mut self,
        step: &ActionStep,
        fw: u32,
        fh: u32,
        stream: OutputRect,
    ) -> Result<(), InputError> {
        let opts: HashMap<&str, Value<'_>> = HashMap::new();
        let num = |k: &str| -> Result<f64, InputError> {
            step.args
                .get(k)
                .and_then(|v| v.as_f64())
                .filter(|v| v.is_finite())
                .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, format!("missing '{k}'")))
        };
        let conn = self.conn.clone();
        let proxy = Self::make_rd_proxy(&conn)?;
        match step.kind.as_str() {
            "move" => {
                let (ax, ay) = map_pointer_to_extent(num("x")?, num("y")?, fw, fh, stream, &[]);
                let rx = (ax as f64 / 65_535.0) * stream.width;
                let ry = (ay as f64 / 65_535.0) * stream.height;
                let _: () = proxy
                    .call("NotifyPointerMotionAbsolute", &(self.session_path.as_ref(), opts, self.node_id, rx, ry))
                    .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                Ok(())
            }
            "click" => {
                let (ax, ay) = map_pointer_to_extent(num("x")?, num("y")?, fw, fh, stream, &[]);
                let rx = (ax as f64 / 65_535.0) * stream.width;
                let ry = (ay as f64 / 65_535.0) * stream.height;
                let btn = button_code(
                    step.args.get("button").and_then(|v| v.as_str()).unwrap_or("left"),
                )? as i32;
                let count = step.args.get("count").and_then(|v| v.as_u64()).unwrap_or(1).clamp(1, 3);
                let _: () = proxy
                    .call("NotifyPointerMotionAbsolute", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), self.node_id, rx, ry))
                    .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                for _ in 0..count {
                    let _: () = proxy
                        .call("NotifyPointerButton", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), btn, 1u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                    thread::sleep(Duration::from_millis(15));
                    let _: () = proxy
                        .call("NotifyPointerButton", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), btn, 0u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                    thread::sleep(Duration::from_millis(40));
                }
                Ok(())
            }
            "scroll" => {
                let dx = step.args.get("dx").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let dy = step.args.get("dy").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                if dy != 0 {
                    let _: () = proxy
                        .call("NotifyPointerAxisDiscrete", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), 0u32, dy.clamp(-100, 100)))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                }
                if dx != 0 {
                    let _: () = proxy
                        .call("NotifyPointerAxisDiscrete", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), 1u32, dx.clamp(-100, 100)))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                }
                Ok(())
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
                    let sym = match ch {
                        '\n' => 0xFF0D_i32,
                        '\t' => 0xFF09_i32,
                        c if c.is_control() => {
                            return Err(InputError::new(
                                error_code::INVALID_PAYLOAD,
                                "control char rejected",
                            ))
                        }
                        c => unicode_to_keysym(c) as i32,
                    };
                    let _: () = proxy
                        .call("NotifyKeyboardKeysym", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), sym, 1u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                    thread::sleep(Duration::from_millis(3));
                    let _: () = proxy
                        .call("NotifyKeyboardKeysym", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), sym, 0u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                }
                Ok(())
            }
            "key_chord" => {
                let arr = step
                    .args
                    .get("keys")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| InputError::new(error_code::INVALID_PAYLOAD, "missing keys"))?;
                let mut syms = Vec::new();
                for item in arr {
                    let name = item.as_str().unwrap_or("");
                    let sym = named_to_keysym(name, &mut self.keymap)?;
                    let _: () = proxy
                        .call("NotifyKeyboardKeysym", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), sym, 1u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                    self.held_keysyms.push(sym);
                    syms.push(sym);
                }
                for sym in syms.into_iter().rev() {
                    let _: () = proxy
                        .call("NotifyKeyboardKeysym", &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), sym, 0u32))
                        .map_err(|e| InputError::new(error_code::INPUT_FAILED, e.to_string()))?;
                    self.held_keysyms.retain(|&s| s != sym);
                }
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
            _ => Ok(()),
        }
    }

    fn release_all(&mut self) {
        let conn = self.conn.clone();
        if let Ok(proxy) = Self::make_rd_proxy(&conn) {
            for btn in self.held_buttons.drain(..).rev() {
                let _: Result<(), _> = proxy.call(
                    "NotifyPointerButton",
                    &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), btn, 0u32),
                );
            }
            for sym in self.held_keysyms.drain(..).rev() {
                let _: Result<(), _> = proxy.call(
                    "NotifyKeyboardKeysym",
                    &(self.session_path.as_ref(), HashMap::<&str, Value<'_>>::new(), sym, 0u32),
                );
            }
        };
    }

    fn held_names(&self) -> Vec<String> {
        let mut out = Vec::new();
        for b in &self.held_buttons {
            out.push(format!("mouse:0x{b:x}"));
        }
        for s in &self.held_keysyms {
            out.push(format!("sym:0x{s:x}"));
        }
        out
    }
}

impl Drop for RemoteDesktopInput {
    fn drop(&mut self) {
        self.release_all();
    }
}

#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
fn named_to_keysym(name: &str, _km: &mut KeymapState) -> Result<i32, InputError> {
    let lower = name.trim().to_ascii_lowercase();
    let sym = match lower.as_str() {
        "ctrl" | "control" | "control_l" | "lctrl" => 0xFFE3,
        "shift" | "shift_l" | "lshift" => 0xFFE1,
        "alt" | "alt_l" | "lalt" | "meta" => 0xFFE9,
        "super" | "super_l" | "win" | "logo" | "mod4" => 0xFFEB,
        "return" | "enter" => 0xFF0D,
        "tab" => 0xFF09,
        "backspace" | "bksp" => 0xFF08,
        "delete" | "del" => 0xFFFF,
        "escape" | "esc" => 0xFF1B,
        "up" => 0xFF52,
        "down" => 0xFF54,
        "left" => 0xFF51,
        "right" => 0xFF53,
        "f1" => 0xFFBE, "f2" => 0xFFBF, "f3" => 0xFFC0, "f4" => 0xFFC1,
        "f5" => 0xFFC2, "f6" => 0xFFC3, "f7" => 0xFFC4, "f8" => 0xFFC5,
        "f9" => 0xFFC6, "f10" => 0xFFC7, "f11" => 0xFFC8, "f12" => 0xFFC9,
        _ => {
            let mut chars = name.chars();
            match (chars.next(), chars.next()) {
                (Some(ch), None) => unicode_to_keysym(ch) as i32,
                _ => {
                    return Err(InputError::new(
                        error_code::INVALID_PAYLOAD,
                        format!("unknown keysym '{name}'"),
                    ))
                }
            }
        }
    };
    Ok(sym)
}
