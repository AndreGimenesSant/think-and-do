//! End-to-end `--fake` daemon integration tests over real Unix domain sockets (`tad.ipc/1`).

use serde_json::{json, Value};
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_think-and-do-linux")
}

fn send_env(w: &mut UnixStream, msg: &str, sid: &str, id: &str, body: Value) {
    let env = json!({
        "v": 1,
        "msg": msg,
        "id": id,
        "ts": 1000,
        "sid": sid,
        "body": body,
    });
    let mut line = serde_json::to_vec(&env).unwrap();
    line.push(b'\n');
    w.write_all(&line).unwrap();
}

fn recv_env(r: &mut BufReader<UnixStream>) -> Value {
    let mut line = String::new();
    let n = r.read_line(&mut line).unwrap();
    assert!(n > 0, "unexpected EOF on brain.sock");
    serde_json::from_str(&line).unwrap()
}

fn send_control(runtime_dir: &Path, req: Value) -> Value {
    let sock = runtime_dir.join("control.sock");
    let mut s = UnixStream::connect(&sock).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    let mut line = serde_json::to_vec(&req).unwrap();
    line.push(b'\n');
    s.write_all(&line).unwrap();
    let mut br = BufReader::new(s);
    let mut reply = String::new();
    br.read_line(&mut reply).unwrap();
    serde_json::from_str(&reply).unwrap()
}

fn wait_for_file(path: &Path, timeout: Duration) {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.exists() {
            return;
        }
        thread::sleep(Duration::from_millis(25));
    }
    panic!("timed out waiting for {}", path.display());
}

fn wait_exit(mut child: Child, timeout: Duration) -> i32 {
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(st) = child.try_wait().unwrap() {
            return st.code().unwrap_or(-1);
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            panic!("daemon failed to exit cleanly");
        }
        thread::sleep(Duration::from_millis(25));
    }
}

#[test]
fn read_only_daemon_rejects_drive_switch_and_action_batch() {
    let tmp = tempfile::tempdir().unwrap();
    let rt = tmp.path().join("rt");
    fs::create_dir_all(&rt).unwrap();
    fs::set_permissions(&rt, fs::Permissions::from_mode(0o700)).unwrap();

    let brain_sock = rt.join("brain.sock");
    let listener = UnixListener::bind(&brain_sock).unwrap();

    let (done_tx, done_rx) = mpsc::channel();
    let server = thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        let mut w = stream.try_clone().unwrap();
        let mut r = BufReader::new(stream);

        let open = recv_env(&mut r);
        assert_eq!(open["msg"], "open_session");
        assert_eq!(open["body"]["drive_permitted"], false);
        assert_eq!(open["body"]["mode"], "guide");

        send_env(
            &mut w,
            "session_ready",
            "sess_ro",
            "e_1",
            json!({
                "session_id": "sess_ro",
                "engine_version": "1.0.0",
                "mode": "guide",
                "provider_label": "fake:test",
                "coord_space": "norm1000",
                "limits": {"max_turns": 6, "max_seconds": 90, "max_new_tabs": 0}
            }),
        );

        // Attempt illegal action_batch in guide mode -> must reject with mode_read_only.
        send_env(
            &mut w,
            "action_batch",
            "sess_ro",
            "e_2",
            json!({
                "job_id": "j1",
                "batch_id": "b1",
                "frame_size": [1280, 832],
                "steps": [{"step_id": "s1", "kind": "click", "args": {"x": 10, "y": 10, "button": "left", "count": 1}}]
            }),
        );
        let outcome = recv_env(&mut r);
        assert_eq!(outcome["msg"], "step_outcome");
        assert_eq!(outcome["body"]["ok"], false);
        assert_eq!(outcome["body"]["error_code"], "mode_read_only");

        // Expect switch_mode(answer), clear_overlay feedback, and close_session.
        let mut saw_switch = false;
        let mut saw_cleared = false;
        let mut saw_close = false;
        for _ in 0..8 {
            let ev = recv_env(&mut r);
            match ev["msg"].as_str().unwrap_or("") {
                "switch_mode" => {
                    assert_eq!(ev["body"]["mode"], "answer");
                    saw_switch = true;
                    // Verify answer mode also refuses action_batch.
                    send_env(
                        &mut w,
                        "action_batch",
                        "sess_ro",
                        "e_3",
                        json!({
                            "job_id": "j2",
                            "batch_id": "b2",
                            "frame_size": [1280, 832],
                            "steps": [{"step_id": "s1", "kind": "type_text", "args": {"text": "nope"}}]
                        }),
                    );
                }
                "step_outcome" => {
                    assert_eq!(ev["body"]["error_code"], "mode_read_only");
                }
                "ink_feedback" => {
                    assert_eq!(ev["body"]["action"], "cleared");
                    saw_cleared = true;
                }
                "close_session" => {
                    saw_close = true;
                    break;
                }
                _ => {}
            }
        }
        done_tx.send((saw_switch, saw_cleared, saw_close)).unwrap();
    });

    let child = Command::new(bin_path())
        .args(["--daemon", "--fake", "--runtime-dir", rt.to_str().unwrap()])
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();

    wait_for_file(&rt.join("control.sock"), Duration::from_secs(5));
    thread::sleep(Duration::from_millis(120));

    // Refuses switch_mode to drive without --allow-drive.
    let deny = send_control(&rt, json!({"v": 1, "op": "switch_mode", "mode": "drive"}));
    assert_eq!(deny["ok"], false);
    assert_eq!(deny["error_code"], "drive_not_permitted");

    // Allows switch_mode to answer.
    let sw = send_control(&rt, json!({"v": 1, "op": "switch_mode", "mode": "answer"}));
    assert_eq!(sw["ok"], true);
    thread::sleep(Duration::from_millis(100));

    // Clear overlay triggers ink_feedback.
    let clr = send_control(&rt, json!({"v": 1, "op": "clear_overlay"}));
    assert_eq!(clr["ok"], true);

    // Shutdown cleanly.
    let q = send_control(&rt, json!({"v": 1, "op": "shutdown"}));
    assert_eq!(q["ok"], true);
    assert_eq!(wait_exit(child, Duration::from_secs(5)), 0);

    let (saw_switch, saw_cleared, saw_close) = done_rx.recv_timeout(Duration::from_secs(3)).unwrap();
    server.join().unwrap();
    assert!(saw_switch && saw_cleared && saw_close);

    assert!(!rt.join("control.sock").exists());
    let desk_path = rt.join("desktop.json");
    assert_eq!(fs::metadata(&desk_path).unwrap().permissions().mode() & 0o777, 0o600);
    let desk: Value = serde_json::from_str(&fs::read_to_string(&desk_path).unwrap()).unwrap();
    assert_eq!(desk["running"], false);
    assert_eq!(desk["state"], "stopped");
}

#[test]
fn drive_daemon_roundtrip_replace_approve_and_halt() {
    let tmp = tempfile::tempdir().unwrap();
    let rt = tmp.path().join("rt");
    fs::create_dir_all(&rt).unwrap();
    fs::set_permissions(&rt, fs::Permissions::from_mode(0o700)).unwrap();

    let brain_sock = rt.join("brain.sock");
    let listener = UnixListener::bind(&brain_sock).unwrap();

    let server = thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        let mut w = stream.try_clone().unwrap();
        let mut r = BufReader::new(stream);

        let open = recv_env(&mut r);
        assert_eq!(open["body"]["drive_permitted"], true);
        send_env(
            &mut w,
            "session_ready",
            "sess_drv",
            "e_1",
            json!({
                "session_id": "sess_drv",
                "engine_version": "1.0.0",
                "mode": "drive",
                "provider_label": "fake:test",
                "coord_space": "norm1000",
                "limits": {"max_turns": 12, "max_seconds": 120, "max_new_tabs": 1}
            }),
        );

        let mut saw_frame = false;
        let mut saw_step_ok = false;
        let mut saw_apr_allow = false;
        let mut saw_halt = false;
        let mut prompt_count = 0;

        loop {
            let ev = recv_env(&mut r);
            match ev["msg"].as_str().unwrap_or("") {
                "screen_frame" => {
                    assert_eq!(ev["body"]["mime"], "image/jpeg");
                    assert!(!ev["body"]["data_b64"].as_str().unwrap().is_empty());
                    saw_frame = true;
                }
                "user_prompt" => {
                    prompt_count += 1;
                    if prompt_count == 1 {
                        send_env(&mut w, "job_state", "sess_drv", "e_2", json!({"job_id": "j1", "phase": "started"}));
                        send_env(
                            &mut w,
                            "action_batch",
                            "sess_drv",
                            "e_3",
                            json!({
                                "job_id": "j1",
                                "batch_id": "b1",
                                "frame_size": [1280, 832],
                                "steps": [{"step_id": "s1", "kind": "click", "args": {"x": 100, "y": 200, "button": "left", "count": 1}}]
                            }),
                        );
                    } else if prompt_count == 2 {
                        assert_eq!(ev["body"]["replace_active"], true);
                        send_env(&mut w, "job_state", "sess_drv", "e_5", json!({"job_id": "j1", "phase": "replaced", "replaced_by": "j2"}));
                        send_env(&mut w, "job_state", "sess_drv", "e_6", json!({"job_id": "j2", "phase": "started"}));
                        // Late halt from j1 must be ignored by overlay store.
                        send_env(&mut w, "job_state", "sess_drv", "e_7", json!({"job_id": "j1", "phase": "halted", "error": "stale"}));
                        send_env(
                            &mut w,
                            "approval_prompt",
                            "sess_drv",
                            "e_8",
                            json!({
                                "approval_id": "apr_1",
                                "job_id": "j2",
                                "step_summary": "Close tab",
                                "risk_category": "close_or_quit",
                                "expires_s": 60
                            }),
                        );
                    }
                }
                "step_outcome" => {
                    assert_eq!(ev["body"]["ok"], true);
                    saw_step_ok = true;
                }
                "approval_response" => {
                    assert_eq!(ev["body"]["approval_id"], "apr_1");
                    assert_eq!(ev["body"]["decision"], "allow");
                    saw_apr_allow = true;
                }
                "emergency_stop" => {
                    assert_eq!(ev["body"]["source"], "ui");
                    saw_halt = true;
                }
                "close_session" => break,
                _ => {}
            }
        }
        assert!(saw_frame && saw_step_ok && saw_apr_allow && saw_halt);
    });

    let child = Command::new(bin_path())
        .args([
            "--daemon",
            "--mode",
            "drive",
            "--allow-drive",
            "--fake",
            "--runtime-dir",
            rt.to_str().unwrap(),
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();

    wait_for_file(&rt.join("control.sock"), Duration::from_secs(5));

    // 1. Submit initial prompt -> executes click batch.
    assert_eq!(
        send_control(&rt, json!({"v": 1, "op": "submit", "text": "click button", "source": "cli"}))["ok"],
        true
    );
    thread::sleep(Duration::from_millis(150));

    // 2. Steer with replace_active -> stale halt ignored, approval requested.
    assert_eq!(
        send_control(
            &rt,
            json!({"v": 1, "op": "submit", "text": "close tab", "replace_active": true, "source": "voice"})
        )["ok"],
        true
    );
    thread::sleep(Duration::from_millis(180));

    let st = send_control(&rt, json!({"v": 1, "op": "status"}));
    assert_eq!(st["state"]["state"], "confirming");
    assert_eq!(st["state"]["job_id"], "j2");
    assert_eq!(st["state"]["last_error"], "");

    // 3. Approve pending prompt.
    assert_eq!(
        send_control(&rt, json!({"v": 1, "op": "approve", "approval_id": "apr_1", "allow": true}))["ok"],
        true
    );
    thread::sleep(Duration::from_millis(100));

    // 4. Emergency halt + shutdown.
    assert_eq!(send_control(&rt, json!({"v": 1, "op": "halt", "reason": "test"}))["ok"], true);
    thread::sleep(Duration::from_millis(100));
    assert_eq!(send_control(&rt, json!({"v": 1, "op": "shutdown"}))["ok"], true);

    assert_eq!(wait_exit(child, Duration::from_secs(5)), 0);
    server.join().unwrap();
}
