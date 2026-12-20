//! Overlay state projection, `desktop.json` atomic `0600` writer, cap 24, and stale-job guard.

use crate::protocol::{atomic_write_json, now_ms, MAX_OVERLAY_ITEMS};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::VecDeque;
use std::path::Path;

const MAX_REPLACED_JOB_IDS: usize = 32;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PendingApproval {
    pub approval_id: String,
    pub job_id: String,
    pub step_summary: String,
    pub risk_category: String,
    pub expires_s: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ActiveCursor {
    pub x: f64,
    pub y: f64,
    pub action: String,
    pub seq: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DesktopState {
    pub running: bool,
    pub state: String,
    pub mode: String,
    pub session_id: String,
    pub job_id: String,
    pub label: String,
    pub last_request: String,
    pub last_say: String,
    pub done_summary: String,
    pub answer_card: String,
    pub last_error: String,
    pub error_code: String,
    pub last_phase: String,
    pub expects_reply: bool,
    pub steps_total: u32,
    pub pending_approval: Option<PendingApproval>,
    pub drawings: Vec<Value>,
    pub active_cursor: Option<ActiveCursor>,
    pub updated_ms: u64,
}

impl DesktopState {
    pub fn new(mode: &str) -> Self {
        Self {
            running: true,
            state: "idle".to_string(),
            mode: mode.to_string(),
            session_id: String::new(),
            job_id: String::new(),
            label: String::new(),
            last_request: String::new(),
            last_say: String::new(),
            done_summary: String::new(),
            answer_card: String::new(),
            last_error: String::new(),
            error_code: String::new(),
            last_phase: String::new(),
            expects_reply: false,
            steps_total: 0,
            pending_approval: None,
            drawings: Vec::new(),
            active_cursor: None,
            updated_ms: now_ms(),
        }
    }

    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).unwrap_or(Value::Null)
    }
}

pub struct OverlayStore {
    pub snapshot: DesktopState,
    cursor_seq: u64,
    replaced_job_ids: VecDeque<String>,
    dirty: bool,
}

impl OverlayStore {
    pub fn new(mode: &str) -> Self {
        Self {
            snapshot: DesktopState::new(mode),
            cursor_seq: 0,
            replaced_job_ids: VecDeque::new(),
            dirty: true,
        }
    }

    pub fn mark_dirty(&mut self) {
        self.snapshot.updated_ms = now_ms();
        self.dirty = true;
    }

    pub fn flush(&mut self, path: &Path) -> std::io::Result<()> {
        if !self.dirty {
            return Ok(());
        }
        atomic_write_json(path, &self.snapshot)?;
        self.dirty = false;
        Ok(())
    }

    pub fn is_replaced(&self, job_id: &str) -> bool {
        !job_id.is_empty() && self.replaced_job_ids.iter().any(|id| id == job_id)
    }

    pub fn record_replaced(&mut self, job_id: String) {
        if job_id.is_empty() || self.is_replaced(&job_id) {
            return;
        }
        if self.replaced_job_ids.len() >= MAX_REPLACED_JOB_IDS {
            self.replaced_job_ids.pop_front();
        }
        self.replaced_job_ids.push_back(job_id);
    }

    pub fn on_submit(&mut self, text: &str) {
        self.snapshot.last_request = text.to_string();
        self.snapshot.last_error.clear();
        self.snapshot.error_code.clear();
        self.snapshot.last_say.clear();
        self.snapshot.done_summary.clear();
        self.snapshot.answer_card.clear();
        self.snapshot.active_cursor = None;
        self.snapshot.pending_approval = None;
        self.snapshot.last_phase = "started".to_string();
        self.snapshot.expects_reply = false;
        self.snapshot.state = "thinking".to_string();
        self.snapshot.steps_total = 0;
        self.mark_dirty();
    }

    pub fn set_step_cursor(&mut self, norm_x: f64, norm_y: f64, action: &str) {
        self.cursor_seq += 1;
        self.snapshot.active_cursor = Some(ActiveCursor {
            x: norm_x.clamp(0.0, 1.0),
            y: norm_y.clamp(0.0, 1.0),
            action: action.to_string(),
            seq: self.cursor_seq,
        });
        self.mark_dirty();
    }

    pub fn clear_overlay(&mut self) {
        self.snapshot.drawings.clear();
        self.snapshot.answer_card.clear();
        self.snapshot.done_summary.clear();
        self.snapshot.last_say.clear();
        self.snapshot.active_cursor = None;
        self.mark_dirty();
    }

    pub fn apply_ink_update(&mut self, body: &Value) {
        let op = body.get("op").and_then(Value::as_str).unwrap_or("");
        match op {
            "clear" => {
                self.snapshot.drawings.clear();
                self.snapshot.answer_card.clear();
                self.snapshot.active_cursor = None;
            }
            "replace" => {
                self.snapshot.drawings.clear();
                if let Some(items) = body.get("items").and_then(Value::as_array) {
                    self.push_drawings(items);
                }
            }
            "add" => {
                if let Some(items) = body.get("items").and_then(Value::as_array) {
                    self.push_drawings(items);
                }
            }
            "remove" => {
                if let Some(items) = body.get("items").and_then(Value::as_array) {
                    let remove_ids: Vec<&str> = items
                        .iter()
                        .filter_map(|v| v.get("item_id").and_then(Value::as_str).or_else(|| v.as_str()))
                        .collect();
                    self.snapshot.drawings.retain(|d| {
                        let id = d.get("item_id").and_then(Value::as_str).unwrap_or("");
                        !remove_ids.contains(&id)
                    });
                }
            }
            "cursor" => {}
            "answer" => {}
            _ => return,
        }

        if let Some(cursor) = body.get("cursor").and_then(Value::as_object) {
            if let (Some(x), Some(y)) = (
                cursor.get("x").and_then(Value::as_f64),
                cursor.get("y").and_then(Value::as_f64),
            ) {
                self.cursor_seq += 1;
                self.snapshot.active_cursor = Some(ActiveCursor {
                    x: x.clamp(0.0, 1.0),
                    y: y.clamp(0.0, 1.0),
                    action: cursor
                        .get("action")
                        .and_then(Value::as_str)
                        .unwrap_or("move")
                        .to_string(),
                    seq: self.cursor_seq,
                });
            }
        }
        if let Some(ans) = body.get("answer_text").and_then(Value::as_str) {
            self.snapshot.answer_card = ans.to_string();
        }
        self.mark_dirty();
    }

    fn push_drawings(&mut self, items: &[Value]) {
        for item in items {
            if !item.is_object() {
                continue;
            }
            self.snapshot.drawings.push(item.clone());
        }
        if self.snapshot.drawings.len() > MAX_OVERLAY_ITEMS {
            let overflow = self.snapshot.drawings.len() - MAX_OVERLAY_ITEMS;
            self.snapshot.drawings.drain(0..overflow);
        }
    }

    /// Returns `Some(terminal_phase)` when the event transitions the current job to a terminal state.
    pub fn apply_job_state(&mut self, body: &Value) -> Option<String> {
        let job_id = body.get("job_id").and_then(Value::as_str).unwrap_or("");
        let phase = body.get("phase").and_then(Value::as_str).unwrap_or("");

        // Ignore late terminal events from jobs already replaced by mid-task steering.
        if phase != "started" && phase != "replaced" && self.is_replaced(job_id) {
            return None;
        }

        match phase {
            "started" => {
                self.snapshot.job_id = job_id.to_string();
                self.snapshot.last_phase = phase.to_string();
                self.snapshot.expects_reply = false;
                self.snapshot.state = "thinking".to_string();
                self.snapshot.last_error.clear();
                self.snapshot.error_code.clear();
                self.mark_dirty();
                None
            }
            "replaced" => {
                self.record_replaced(job_id.to_string());
                if let Some(new_id) = body.get("replaced_by").and_then(Value::as_str) {
                    if !new_id.is_empty() {
                        self.snapshot.job_id = new_id.to_string();
                    }
                }
                self.snapshot.last_phase = phase.to_string();
                self.snapshot.expects_reply = false;
                self.snapshot.pending_approval = None;
                self.mark_dirty();
                Some("replaced".to_string())
            }
            "completed" | "asked" | "unverified" => {
                if let Some(sum) = body.get("summary").and_then(Value::as_str) {
                    self.snapshot.done_summary = sum.to_string();
                }
                self.snapshot.last_phase = phase.to_string();
                self.snapshot.expects_reply = phase == "asked";
                self.snapshot.state = "idle".to_string();
                self.snapshot.label.clear();
                self.snapshot.pending_approval = None;
                self.snapshot.active_cursor = None;
                self.mark_dirty();
                Some(phase.to_string())
            }
            "halted" | "stuck" | "limit_reached" | "timed_out" | "failed" => {
                if let Some(sum) = body.get("summary").and_then(Value::as_str) {
                    self.snapshot.done_summary = sum.to_string();
                }
                if let Some(code) = body.get("error_code").and_then(Value::as_str) {
                    self.snapshot.error_code = code.to_string();
                }
                if let Some(err) = body.get("error").and_then(Value::as_str) {
                    self.snapshot.last_error = err.to_string();
                }
                self.snapshot.last_phase = phase.to_string();
                self.snapshot.expects_reply = false;
                self.snapshot.state = "idle".to_string();
                self.snapshot.label.clear();
                self.snapshot.pending_approval = None;
                self.snapshot.active_cursor = None;
                self.mark_dirty();
                Some(phase.to_string())
            }
            _ => None,
        }
    }

    pub fn set_stopped(&mut self) {
        self.snapshot.running = false;
        self.snapshot.state = "stopped".to_string();
        self.snapshot.pending_approval = None;
        self.snapshot.active_cursor = None;
        self.mark_dirty();
    }

    pub fn set_reconnecting(&mut self) {
        self.snapshot.state = "reconnecting".to_string();
        self.snapshot.pending_approval = None;
        self.snapshot.active_cursor = None;
        self.mark_dirty();
    }

    pub fn set_takeover_notice(&mut self, ui_lang: &str) {
        let msg = if ui_lang == "pt" {
            "Você assumiu o controle"
        } else {
            "You took control"
        };
        self.snapshot.state = "idle".to_string();
        self.snapshot.label = msg.to_string();
        self.snapshot.last_say = msg.to_string();
        self.snapshot.pending_approval = None;
        self.snapshot.active_cursor = None;
        self.mark_dirty();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn drawings_capped_at_24_fifo() {
        let mut store = OverlayStore::new("guide");
        let items: Vec<Value> = (0..30)
            .map(|i| json!({"item_id": format!("d_{i}"), "kind": "box"}))
            .collect();
        store.apply_ink_update(&json!({"op": "add", "items": items}));
        assert_eq!(store.snapshot.drawings.len(), MAX_OVERLAY_ITEMS);
        assert_eq!(store.snapshot.drawings[0]["item_id"], "d_6");
        assert_eq!(store.snapshot.drawings[23]["item_id"], "d_29");
    }

    #[test]
    fn replaced_job_late_events_are_ignored() {
        let mut store = OverlayStore::new("drive");
        store.apply_job_state(&json!({"job_id": "j1", "phase": "started"}));
        store.apply_job_state(&json!({"job_id": "j1", "phase": "replaced", "replaced_by": "j2"}));
        store.apply_job_state(&json!({"job_id": "j2", "phase": "started"}));
        assert_eq!(store.snapshot.state, "thinking");
        assert_eq!(store.snapshot.job_id, "j2");

        // Late halt from j1 must not clobber active j2.
        let res = store.apply_job_state(&json!({"job_id": "j1", "phase": "halted", "error": "late"}));
        assert!(res.is_none());
        assert_eq!(store.snapshot.state, "thinking");
        assert_eq!(store.snapshot.last_error, "");
    }

    #[test]
    fn clear_overlay_resets_expected_fields() {
        let mut store = OverlayStore::new("answer");
        store.snapshot.answer_card = "hello".to_string();
        store.snapshot.last_say = "note".to_string();
        store.snapshot.done_summary = "done".to_string();
        store.apply_ink_update(&json!({"op": "add", "items": [{"item_id": "x"}]}));
        store.clear_overlay();
        assert!(store.snapshot.drawings.is_empty());
        assert!(store.snapshot.answer_card.is_empty());
        assert!(store.snapshot.last_say.is_empty());
        assert!(store.snapshot.done_summary.is_empty());
        assert!(store.snapshot.active_cursor.is_none());
    }

    #[test]
    fn phase_expects_reply_and_step_cursor_tracking() {
        let mut store = OverlayStore::new("drive");
        store.on_submit("abra o youtube");
        assert_eq!(store.snapshot.last_phase, "started");
        assert!(!store.snapshot.expects_reply);

        store.set_step_cursor(0.25, 0.75, "click");
        let cur1 = store.snapshot.active_cursor.as_ref().unwrap();
        assert_eq!((cur1.x, cur1.y, cur1.action.as_str(), cur1.seq), (0.25, 0.75, "click", 1));

        store.set_step_cursor(1.5, -0.2, "drag");
        let cur2 = store.snapshot.active_cursor.as_ref().unwrap();
        assert_eq!((cur2.x, cur2.y, cur2.action.as_str(), cur2.seq), (1.0, 0.0, "drag", 2));

        store.apply_job_state(&json!({"job_id": "j1", "phase": "asked", "summary": "Qual?"}));
        assert_eq!(store.snapshot.last_phase, "asked");
        assert!(store.snapshot.expects_reply);

        store.apply_job_state(&json!({"job_id": "j2", "phase": "completed", "summary": "Pronto"}));
        assert_eq!(store.snapshot.last_phase, "completed");
        assert!(!store.snapshot.expects_reply);
        assert!(store.snapshot.active_cursor.is_none());
    }
}
