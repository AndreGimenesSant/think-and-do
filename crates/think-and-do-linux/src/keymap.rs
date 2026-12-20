//! Real Linux evdev XKB v1 keymap generator, safe dynamic Unicode pool, and modifier tracking.

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Seek, SeekFrom, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::OwnedFd;
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

const XKB_OFFSET: u32 = 8;
static KEYMAP_SEQ: AtomicU64 = AtomicU64::new(1);

// XKB modifier mask bits (standard evdev layout).
pub const MOD_SHIFT: u32 = 1 << 0;
pub const MOD_LOCK: u32 = 1 << 1;
pub const MOD_CTRL: u32 = 1 << 2;
pub const MOD_ALT: u32 = 1 << 3;
pub const MOD_SUPER: u32 = 1 << 6;

// Linux evdev hardware keycodes (<linux/input-event-codes.h>).
pub const KEY_ESC: u32 = 1;
pub const KEY_1: u32 = 2;
pub const KEY_2: u32 = 3;
pub const KEY_3: u32 = 4;
pub const KEY_4: u32 = 5;
pub const KEY_5: u32 = 6;
pub const KEY_6: u32 = 7;
pub const KEY_7: u32 = 8;
pub const KEY_8: u32 = 9;
pub const KEY_9: u32 = 10;
pub const KEY_0: u32 = 11;
pub const KEY_MINUS: u32 = 12;
pub const KEY_EQUAL: u32 = 13;
pub const KEY_BACKSPACE: u32 = 14;
pub const KEY_TAB: u32 = 15;
pub const KEY_Q: u32 = 16;
pub const KEY_W: u32 = 17;
pub const KEY_E: u32 = 18;
pub const KEY_R: u32 = 19;
pub const KEY_T: u32 = 20;
pub const KEY_Y: u32 = 21;
pub const KEY_U: u32 = 22;
pub const KEY_I: u32 = 23;
pub const KEY_O: u32 = 24;
pub const KEY_P: u32 = 25;
pub const KEY_LEFTBRACE: u32 = 26;
pub const KEY_RIGHTBRACE: u32 = 27;
pub const KEY_ENTER: u32 = 28;
pub const KEY_LEFTCTRL: u32 = 29;
pub const KEY_A: u32 = 30;
pub const KEY_S: u32 = 31;
pub const KEY_D: u32 = 32;
pub const KEY_F: u32 = 33;
pub const KEY_G: u32 = 34;
pub const KEY_H: u32 = 35;
pub const KEY_J: u32 = 36;
pub const KEY_K: u32 = 37;
pub const KEY_L: u32 = 38;
pub const KEY_SEMICOLON: u32 = 39;
pub const KEY_APOSTROPHE: u32 = 40;
pub const KEY_GRAVE: u32 = 41;
pub const KEY_LEFTSHIFT: u32 = 42;
pub const KEY_BACKSLASH: u32 = 43;
pub const KEY_Z: u32 = 44;
pub const KEY_X: u32 = 45;
pub const KEY_C: u32 = 46;
pub const KEY_V: u32 = 47;
pub const KEY_B: u32 = 48;
pub const KEY_N: u32 = 49;
pub const KEY_M: u32 = 50;
pub const KEY_COMMA: u32 = 51;
pub const KEY_DOT: u32 = 52;
pub const KEY_SLASH: u32 = 53;
pub const KEY_RIGHTSHIFT: u32 = 54;
pub const KEY_LEFTALT: u32 = 56;
pub const KEY_SPACE: u32 = 57;
pub const KEY_CAPSLOCK: u32 = 58;
pub const KEY_F1: u32 = 59;
pub const KEY_F2: u32 = 60;
pub const KEY_F3: u32 = 61;
pub const KEY_F4: u32 = 62;
pub const KEY_F5: u32 = 63;
pub const KEY_F6: u32 = 64;
pub const KEY_F7: u32 = 65;
pub const KEY_F8: u32 = 66;
pub const KEY_F9: u32 = 67;
pub const KEY_F10: u32 = 68;
pub const KEY_F11: u32 = 87;
pub const KEY_F12: u32 = 88;
pub const KEY_RIGHTCTRL: u32 = 97;
pub const KEY_RIGHTALT: u32 = 100;
pub const KEY_HOME: u32 = 102;
pub const KEY_UP: u32 = 103;
pub const KEY_PAGEUP: u32 = 104;
pub const KEY_LEFT: u32 = 105;
pub const KEY_RIGHT: u32 = 106;
pub const KEY_END: u32 = 107;
pub const KEY_DOWN: u32 = 108;
pub const KEY_PAGEDOWN: u32 = 109;
pub const KEY_INSERT: u32 = 110;
pub const KEY_DELETE: u32 = 111;
pub const KEY_LEFTMETA: u32 = 125;
pub const KEY_RIGHTMETA: u32 = 126;

/// Safe dynamic evdev keycode pool for non-ASCII Unicode (F13..F24 + safe intl keys).
/// Explicitly excludes Chromium/Ozone drop gaps (`195..=199`) and hardware triggers
/// (PrintScreen, Mute, Volume, Power, Suspend, Brightness).
pub const DYNAMIC_POOL_EVDEV: &[u32] = &[
    183, 184, 185, 186, 187, 188, 189, 190, 191, 192, 193, 194, // F13..=F24
    85, 89, 90, 91, 92, 93, 94, 95, // ZENKAKUHANKAKU, RO, KATAKANA, HIRAGANA, HENKAN, MUHENKAN...
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResolvedKey {
    pub evdev: u32,
    pub needs_shift: bool,
    pub keymap_dirty: bool,
}

#[derive(Debug, Clone)]
struct DynamicSlot {
    evdev: u32,
    keysym: u32,
    last_used: u64,
}

#[derive(Debug, Clone)]
pub struct KeymapState {
    slots: Vec<DynamicSlot>,
    use_clock: u64,
    pressed_evdev: HashMap<u32, u32>, // evdev -> keysym
    held_mods: HashMap<u32, u32>,     // evdev -> modifier bit
}

impl Default for KeymapState {
    fn default() -> Self {
        Self::new()
    }
}

impl KeymapState {
    pub fn new() -> Self {
        Self {
            slots: Vec::new(),
            use_clock: 0,
            pressed_evdev: HashMap::new(),
            held_mods: HashMap::new(),
        }
    }

    pub fn held_mod_mask(&self) -> u32 {
        let mut mask = 0u32;
        for &bit in self.held_mods.values() {
            mask |= bit;
        }
        mask
    }

    pub fn record_press(&mut self, evdev: u32, keysym: u32) {
        self.pressed_evdev.insert(evdev, keysym);
        if let Some(bit) = modifier_bit(evdev) {
            self.held_mods.insert(evdev, bit);
        }
    }

    pub fn record_release(&mut self, evdev: u32) {
        self.pressed_evdev.remove(&evdev);
        self.held_mods.remove(&evdev);
    }

    pub fn is_held(&self, evdev: u32) -> bool {
        self.pressed_evdev.contains_key(&evdev)
    }

    pub fn clear_held(&mut self) {
        self.pressed_evdev.clear();
        self.held_mods.clear();
    }

    /// Resolve a Unicode character into an evdev keycode (+ Shift flag) without reloading for ASCII.
    pub fn resolve_char(&mut self, ch: char) -> Result<ResolvedKey, String> {
        if ch == '\n' {
            return Ok(ResolvedKey {
                evdev: KEY_ENTER,
                needs_shift: false,
                keymap_dirty: false,
            });
        }
        if ch == '\t' {
            return Ok(ResolvedKey {
                evdev: KEY_TAB,
                needs_shift: false,
                keymap_dirty: false,
            });
        }
        if ch.is_control() {
            return Err(format!("rejected control character U+{:04X}", ch as u32));
        }
        if let Some((evdev, needs_shift)) = ascii_char_to_evdev(ch) {
            return Ok(ResolvedKey {
                evdev,
                needs_shift,
                keymap_dirty: false,
            });
        }
        let keysym = unicode_to_keysym(ch);
        let (evdev, dirty) = self.alloc_dynamic(keysym)?;
        Ok(ResolvedKey {
            evdev,
            needs_shift: false,
            keymap_dirty: dirty,
        })
    }

    /// Resolve a named key (e.g., `Ctrl`, `Return`, `F4`, `a`) to evdev code.
    pub fn resolve_named(&mut self, name: &str) -> Result<ResolvedKey, String> {
        if let Some(evdev) = named_key_to_evdev(name) {
            return Ok(ResolvedKey {
                evdev,
                needs_shift: false,
                keymap_dirty: false,
            });
        }
        let mut chars = name.chars();
        if let (Some(ch), None) = (chars.next(), chars.next()) {
            return self.resolve_char(ch);
        }
        Err(format!("unknown key name '{name}'"))
    }

    fn alloc_dynamic(&mut self, keysym: u32) -> Result<(u32, bool), String> {
        self.use_clock += 1;
        if let Some(slot) = self.slots.iter_mut().find(|s| s.keysym == keysym) {
            slot.last_used = self.use_clock;
            return Ok((slot.evdev, false));
        }
        // Use any free slot from the safe pool.
        for &evdev in DYNAMIC_POOL_EVDEV {
            if !self.slots.iter().any(|s| s.evdev == evdev) {
                self.slots.push(DynamicSlot {
                    evdev,
                    keysym,
                    last_used: self.use_clock,
                });
                return Ok((evdev, true));
            }
        }
        // Evict least-recently-used slot that is NOT currently held.
        let evict_idx = self
            .slots
            .iter()
            .enumerate()
            .filter(|(_, s)| !self.pressed_evdev.contains_key(&s.evdev))
            .min_by_key(|(_, s)| s.last_used)
            .map(|(i, _)| i)
            .ok_or_else(|| "dynamic Unicode keymap pool exhausted by held keys".to_string())?;
        let slot = &mut self.slots[evict_idx];
        slot.keysym = keysym;
        slot.last_used = self.use_clock;
        Ok((slot.evdev, true))
    }

    /// Generate NUL-terminated XKB v1 keymap string covering US-QWERTY + dynamic Unicode slots.
    pub fn render_xkb_v1(&self) -> Vec<u8> {
        let mut s = String::with_capacity(4096);
        s.push_str("xkb_keymap {\n");
        s.push_str("xkb_keycodes \"thinkanddo\" {\n");
        s.push_str("  minimum = 8;\n  maximum = 255;\n");

        for (ev, name) in BASE_KEYCODE_NAMES {
            s.push_str(&format!("  <{name}> = {};\n", ev + XKB_OFFSET));
        }
        for slot in &self.slots {
            // X11/xkbcomp keycode names are strictly limited to 4 characters (`XkbKeyNameLength`).
            s.push_str(&format!("  <D{:03}> = {};\n", slot.evdev, slot.evdev + XKB_OFFSET));
        }
        s.push_str("};\n");

        s.push_str("xkb_types \"thinkanddo\" {\n");
        s.push_str(
            "  type \"ONE_LEVEL\" { modifiers = none; map[None] = Level1; \
             level_name[Level1] = \"Any\"; };\n",
        );
        s.push_str(
            "  type \"TWO_LEVEL\" { modifiers = Shift; map[None] = Level1; map[Shift] = Level2; \
             level_name[Level1] = \"Base\"; level_name[Level2] = \"Shift\"; };\n",
        );
        s.push_str(
            "  type \"ALPHABETIC\" { modifiers = Shift+Lock; map[None] = Level1; \
             map[Shift] = Level2; map[Lock] = Level2; map[Shift+Lock] = Level1; \
             level_name[Level1] = \"Base\"; level_name[Level2] = \"Caps\"; };\n",
        );
        s.push_str(
            "  type \"KEYPAD\" { modifiers = Shift; map[None] = Level1; map[Shift] = Level2; \
             level_name[Level1] = \"Base\"; level_name[Level2] = \"Number\"; };\n",
        );
        s.push_str("};\n");

        s.push_str("xkb_compatibility \"thinkanddo\" {\n");
        s.push_str("  interpret Shift_L { action = SetMods(modifiers=Shift); };\n");
        s.push_str("  interpret Shift_R { action = SetMods(modifiers=Shift); };\n");
        s.push_str("  interpret Caps_Lock { action = LockMods(modifiers=Lock); };\n");
        s.push_str("  interpret Control_L { action = SetMods(modifiers=Control); };\n");
        s.push_str("  interpret Control_R { action = SetMods(modifiers=Control); };\n");
        s.push_str("  interpret Alt_L { action = SetMods(modifiers=Mod1); };\n");
        s.push_str("  interpret Alt_R { action = SetMods(modifiers=Mod1); };\n");
        s.push_str("  interpret Super_L { action = SetMods(modifiers=Mod4); };\n");
        s.push_str("  interpret Super_R { action = SetMods(modifiers=Mod4); };\n");
        s.push_str("};\n");

        s.push_str("xkb_symbols \"us_tad\" {\n");
        for (name, syms) in BASE_SYMBOLS {
            s.push_str(&format!("  key <{name}> {{ [ {syms} ] }};\n"));
        }
        for slot in &self.slots {
            let sym = format_keysym(slot.keysym);
            s.push_str(&format!("  key <D{:03}> {{ [ {sym} ] }};\n", slot.evdev));
        }
        s.push_str("  modifier_map Shift { <LFSH>, <RTSH> };\n");
        s.push_str("  modifier_map Lock { <CAPS> };\n");
        s.push_str("  modifier_map Control { <LCTL>, <RCTL> };\n");
        s.push_str("  modifier_map Mod1 { <LALT>, <RALT> };\n");
        s.push_str("  modifier_map Mod4 { <LWIN>, <RWIN> };\n");
        s.push_str("};\n};\n\0");
        s.into_bytes()
    }
}

/// Write an XKB keymap to an immediately unlinked temp file inside `runtime_dir` (`0600`).
pub fn create_unlinked_keymap_fd(runtime_dir: &Path, keymap: &[u8]) -> io::Result<(OwnedFd, usize)> {
    let seq = KEYMAP_SEQ.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let path = runtime_dir.join(format!(".xkb.{pid}.{seq}.tmp"));
    let mut file: File = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)?;
    // Unlink immediately so no leftover file ever remains even on SIGKILL.
    let _ = fs::remove_file(&path);
    file.write_all(keymap)?;
    file.seek(SeekFrom::Start(0))?;
    Ok((OwnedFd::from(file), keymap.len()))
}

pub fn unicode_to_keysym(ch: char) -> u32 {
    let cp = ch as u32;
    if (0x0020..=0x007E).contains(&cp) || (0x00A0..=0x00FF).contains(&cp) {
        cp
    } else {
        0x0100_0000 | cp
    }
}

fn format_keysym(ks: u32) -> String {
    if ks >= 0x0100_0000 {
        format!("U{:04X}", ks & 0x00FF_FFFF)
    } else {
        format!("0x{ks:04x}")
    }
}

pub fn modifier_bit(evdev: u32) -> Option<u32> {
    match evdev {
        KEY_LEFTSHIFT | KEY_RIGHTSHIFT => Some(MOD_SHIFT),
        KEY_CAPSLOCK => Some(MOD_LOCK),
        KEY_LEFTCTRL | KEY_RIGHTCTRL => Some(MOD_CTRL),
        KEY_LEFTALT | KEY_RIGHTALT => Some(MOD_ALT),
        KEY_LEFTMETA | KEY_RIGHTMETA => Some(MOD_SUPER),
        _ => None,
    }
}

pub fn ascii_char_to_evdev(ch: char) -> Option<(u32, bool)> {
    let pair = match ch {
        'a' => (KEY_A, false), 'A' => (KEY_A, true),
        'b' => (KEY_B, false), 'B' => (KEY_B, true),
        'c' => (KEY_C, false), 'C' => (KEY_C, true),
        'd' => (KEY_D, false), 'D' => (KEY_D, true),
        'e' => (KEY_E, false), 'E' => (KEY_E, true),
        'f' => (KEY_F, false), 'F' => (KEY_F, true),
        'g' => (KEY_G, false), 'G' => (KEY_G, true),
        'h' => (KEY_H, false), 'H' => (KEY_H, true),
        'i' => (KEY_I, false), 'I' => (KEY_I, true),
        'j' => (KEY_J, false), 'J' => (KEY_J, true),
        'k' => (KEY_K, false), 'K' => (KEY_K, true),
        'l' => (KEY_L, false), 'L' => (KEY_L, true),
        'm' => (KEY_M, false), 'M' => (KEY_M, true),
        'n' => (KEY_N, false), 'N' => (KEY_N, true),
        'o' => (KEY_O, false), 'O' => (KEY_O, true),
        'p' => (KEY_P, false), 'P' => (KEY_P, true),
        'q' => (KEY_Q, false), 'Q' => (KEY_Q, true),
        'r' => (KEY_R, false), 'R' => (KEY_R, true),
        's' => (KEY_S, false), 'S' => (KEY_S, true),
        't' => (KEY_T, false), 'T' => (KEY_T, true),
        'u' => (KEY_U, false), 'U' => (KEY_U, true),
        'v' => (KEY_V, false), 'V' => (KEY_V, true),
        'w' => (KEY_W, false), 'W' => (KEY_W, true),
        'x' => (KEY_X, false), 'X' => (KEY_X, true),
        'y' => (KEY_Y, false), 'Y' => (KEY_Y, true),
        'z' => (KEY_Z, false), 'Z' => (KEY_Z, true),
        '1' => (KEY_1, false), '!' => (KEY_1, true),
        '2' => (KEY_2, false), '@' => (KEY_2, true),
        '3' => (KEY_3, false), '#' => (KEY_3, true),
        '4' => (KEY_4, false), '$' => (KEY_4, true),
        '5' => (KEY_5, false), '%' => (KEY_5, true),
        '6' => (KEY_6, false), '^' => (KEY_6, true),
        '7' => (KEY_7, false), '&' => (KEY_7, true),
        '8' => (KEY_8, false), '*' => (KEY_8, true),
        '9' => (KEY_9, false), '(' => (KEY_9, true),
        '0' => (KEY_0, false), ')' => (KEY_0, true),
        '-' => (KEY_MINUS, false), '_' => (KEY_MINUS, true),
        '=' => (KEY_EQUAL, false), '+' => (KEY_EQUAL, true),
        '[' => (KEY_LEFTBRACE, false), '{' => (KEY_LEFTBRACE, true),
        ']' => (KEY_RIGHTBRACE, false), '}' => (KEY_RIGHTBRACE, true),
        '\\' => (KEY_BACKSLASH, false), '|' => (KEY_BACKSLASH, true),
        ';' => (KEY_SEMICOLON, false), ':' => (KEY_SEMICOLON, true),
        '\'' => (KEY_APOSTROPHE, false), '"' => (KEY_APOSTROPHE, true),
        '`' => (KEY_GRAVE, false), '~' => (KEY_GRAVE, true),
        ',' => (KEY_COMMA, false), '<' => (KEY_COMMA, true),
        '.' => (KEY_DOT, false), '>' => (KEY_DOT, true),
        '/' => (KEY_SLASH, false), '?' => (KEY_SLASH, true),
        ' ' => (KEY_SPACE, false),
        _ => return None,
    };
    Some(pair)
}

pub fn named_key_to_evdev(name: &str) -> Option<u32> {
    match name.trim().to_ascii_lowercase().as_str() {
        "esc" | "escape" => Some(KEY_ESC),
        "return" | "enter" | "kp_enter" => Some(KEY_ENTER),
        "tab" => Some(KEY_TAB),
        "backspace" | "bksp" => Some(KEY_BACKSPACE),
        "delete" | "del" => Some(KEY_DELETE),
        "insert" | "ins" => Some(KEY_INSERT),
        "home" => Some(KEY_HOME),
        "end" => Some(KEY_END),
        "pageup" | "page_up" | "pgup" => Some(KEY_PAGEUP),
        "pagedown" | "page_down" | "pgdn" => Some(KEY_PAGEDOWN),
        "up" => Some(KEY_UP),
        "down" => Some(KEY_DOWN),
        "left" => Some(KEY_LEFT),
        "right" => Some(KEY_RIGHT),
        "space" => Some(KEY_SPACE),
        "shift" | "shift_l" | "lshift" => Some(KEY_LEFTSHIFT),
        "shift_r" | "rshift" => Some(KEY_RIGHTSHIFT),
        "ctrl" | "control" | "control_l" | "ctrl_l" | "lctrl" => Some(KEY_LEFTCTRL),
        "control_r" | "ctrl_r" | "rctrl" => Some(KEY_RIGHTCTRL),
        "alt" | "alt_l" | "lalt" | "meta" => Some(KEY_LEFTALT),
        "alt_r" | "ralt" => Some(KEY_RIGHTALT),
        "super" | "super_l" | "win" | "logo" | "mod4" => Some(KEY_LEFTMETA),
        "super_r" => Some(KEY_RIGHTMETA),
        "caps" | "capslock" | "caps_lock" => Some(KEY_CAPSLOCK),
        "f1" => Some(KEY_F1), "f2" => Some(KEY_F2), "f3" => Some(KEY_F3), "f4" => Some(KEY_F4),
        "f5" => Some(KEY_F5), "f6" => Some(KEY_F6), "f7" => Some(KEY_F7), "f8" => Some(KEY_F8),
        "f9" => Some(KEY_F9), "f10" => Some(KEY_F10), "f11" => Some(KEY_F11), "f12" => Some(KEY_F12),
        _ => None,
    }
}

const BASE_KEYCODE_NAMES: &[(u32, &str)] = &[
    (KEY_ESC, "ESC"), (KEY_1, "AE01"), (KEY_2, "AE02"), (KEY_3, "AE03"), (KEY_4, "AE04"),
    (KEY_5, "AE05"), (KEY_6, "AE06"), (KEY_7, "AE07"), (KEY_8, "AE08"), (KEY_9, "AE09"),
    (KEY_0, "AE10"), (KEY_MINUS, "AE11"), (KEY_EQUAL, "AE12"), (KEY_BACKSPACE, "BKSP"),
    (KEY_TAB, "TAB"), (KEY_Q, "AD01"), (KEY_W, "AD02"), (KEY_E, "AD03"), (KEY_R, "AD04"),
    (KEY_T, "AD05"), (KEY_Y, "AD06"), (KEY_U, "AD07"), (KEY_I, "AD08"), (KEY_O, "AD09"),
    (KEY_P, "AD10"), (KEY_LEFTBRACE, "AD11"), (KEY_RIGHTBRACE, "AD12"), (KEY_ENTER, "RTRN"),
    (KEY_LEFTCTRL, "LCTL"), (KEY_A, "AC01"), (KEY_S, "AC02"), (KEY_D, "AC03"), (KEY_F, "AC04"),
    (KEY_G, "AC05"), (KEY_H, "AC06"), (KEY_J, "AC07"), (KEY_K, "AC08"), (KEY_L, "AC09"),
    (KEY_SEMICOLON, "AC10"), (KEY_APOSTROPHE, "AC11"), (KEY_GRAVE, "TLDE"),
    (KEY_LEFTSHIFT, "LFSH"), (KEY_BACKSLASH, "BKSL"), (KEY_Z, "AB01"), (KEY_X, "AB02"),
    (KEY_C, "AB03"), (KEY_V, "AB04"), (KEY_B, "AB05"), (KEY_N, "AB06"), (KEY_M, "AB07"),
    (KEY_COMMA, "AB08"), (KEY_DOT, "AB09"), (KEY_SLASH, "AB10"), (KEY_RIGHTSHIFT, "RTSH"),
    (KEY_LEFTALT, "LALT"), (KEY_SPACE, "SPCE"), (KEY_CAPSLOCK, "CAPS"),
    (KEY_F1, "FK01"), (KEY_F2, "FK02"), (KEY_F3, "FK03"), (KEY_F4, "FK04"),
    (KEY_F5, "FK05"), (KEY_F6, "FK06"), (KEY_F7, "FK07"), (KEY_F8, "FK08"),
    (KEY_F9, "FK09"), (KEY_F10, "FK10"), (KEY_F11, "FK11"), (KEY_F12, "FK12"),
    (KEY_RIGHTCTRL, "RCTL"), (KEY_RIGHTALT, "RALT"), (KEY_HOME, "HOME"), (KEY_UP, "UP"),
    (KEY_PAGEUP, "PGUP"), (KEY_LEFT, "LEFT"), (KEY_RIGHT, "RGHT"), (KEY_END, "END"),
    (KEY_DOWN, "DOWN"), (KEY_PAGEDOWN, "PGDN"), (KEY_INSERT, "INS"), (KEY_DELETE, "DELE"),
    (KEY_LEFTMETA, "LWIN"), (KEY_RIGHTMETA, "RWIN"),
];

const BASE_SYMBOLS: &[(&str, &str)] = &[
    ("ESC", "Escape"), ("AE01", "1, exclam"), ("AE02", "2, at"), ("AE03", "3, numbersign"),
    ("AE04", "4, dollar"), ("AE05", "5, percent"), ("AE06", "6, asciicircum"),
    ("AE07", "7, ampersand"), ("AE08", "8, asterisk"), ("AE09", "9, parenleft"),
    ("AE10", "0, parenright"), ("AE11", "minus, underscore"), ("AE12", "equal, plus"),
    ("BKSP", "BackSpace"), ("TAB", "Tab"),
    ("AD01", "q, Q"), ("AD02", "w, W"), ("AD03", "e, E"), ("AD04", "r, R"), ("AD05", "t, T"),
    ("AD06", "y, Y"), ("AD07", "u, U"), ("AD08", "i, I"), ("AD09", "o, O"), ("AD10", "p, P"),
    ("AD11", "bracketleft, braceleft"), ("AD12", "bracketright, braceright"),
    ("RTRN", "Return"), ("LCTL", "Control_L"),
    ("AC01", "a, A"), ("AC02", "s, S"), ("AC03", "d, D"), ("AC04", "f, F"), ("AC05", "g, G"),
    ("AC06", "h, H"), ("AC07", "j, J"), ("AC08", "k, K"), ("AC09", "l, L"),
    ("AC10", "semicolon, colon"), ("AC11", "apostrophe, quotedbl"),
    ("TLDE", "grave, asciitilde"), ("LFSH", "Shift_L"), ("BKSL", "backslash, bar"),
    ("AB01", "z, Z"), ("AB02", "x, X"), ("AB03", "c, C"), ("AB04", "v, V"), ("AB05", "b, B"),
    ("AB06", "n, N"), ("AB07", "m, M"), ("AB08", "comma, less"), ("AB09", "period, greater"),
    ("AB10", "slash, question"), ("RTSH", "Shift_R"), ("LALT", "Alt_L"), ("SPCE", "space"),
    ("CAPS", "Caps_Lock"),
    ("FK01", "F1"), ("FK02", "F2"), ("FK03", "F3"), ("FK04", "F4"), ("FK05", "F5"),
    ("FK06", "F6"), ("FK07", "F7"), ("FK08", "F8"), ("FK09", "F9"), ("FK10", "F10"),
    ("FK11", "F11"), ("FK12", "F12"),
    ("RCTL", "Control_R"), ("RALT", "Alt_R"), ("HOME", "Home"), ("UP", "Up"),
    ("PGUP", "Prior"), ("LEFT", "Left"), ("RGHT", "Right"), ("END", "End"), ("DOWN", "Down"),
    ("PGDN", "Next"), ("INS", "Insert"), ("DELE", "Delete"),
    ("LWIN", "Super_L"), ("RWIN", "Super_R"),
];

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ascii_requires_zero_keymap_reloads() {
        let mut km = KeymapState::new();
        for ch in "Hello, World! 123/?\n\t".chars() {
            let r = km.resolve_char(ch).unwrap();
            assert!(!r.keymap_dirty, "unexpected reload for '{ch}'");
        }
        assert!(km.resolve_char('A').unwrap().needs_shift);
        assert!(!km.resolve_char('a').unwrap().needs_shift);
    }

    #[test]
    fn unicode_uses_safe_pool_and_protects_held_keys() {
        let mut km = KeymapState::new();
        // Ensure gap 195..=199 is never in DYNAMIC_POOL_EVDEV.
        for &code in DYNAMIC_POOL_EVDEV {
            assert!(!(195..=199).contains(&code));
        }
        let first = km.resolve_char('é').unwrap();
        assert!(first.keymap_dirty);
        km.record_press(first.evdev, unicode_to_keysym('é'));

        // Fill the rest of the pool and force eviction.
        let extra: Vec<char> = (0..DYNAMIC_POOL_EVDEV.len())
            .map(|i| char::from_u32(0x0100 + i as u32).unwrap())
            .collect();
        for ch in extra {
            let r = km.resolve_char(ch).unwrap();
            assert_ne!(r.evdev, first.evdev, "held dynamic key was evicted!");
        }
        let xkb = km.render_xkb_v1();
        assert!(xkb.ends_with(b"\0"));
    }

    #[test]
    fn modifiers_tracked_independently_left_and_right() {
        let mut km = KeymapState::new();
        km.record_press(KEY_LEFTSHIFT, 0);
        km.record_press(KEY_RIGHTSHIFT, 0);
        assert_eq!(km.held_mod_mask(), MOD_SHIFT);
        km.record_release(KEY_LEFTSHIFT);
        assert_eq!(km.held_mod_mask(), MOD_SHIFT);
        km.record_release(KEY_RIGHTSHIFT);
        assert_eq!(km.held_mod_mask(), 0);
    }

    #[test]
    fn unlinked_keymap_fd_leaves_no_file() {
        let tmp = tempfile::tempdir().unwrap();
        let (fd, len) = create_unlinked_keymap_fd(tmp.path(), b"xkb_keymap{}\0").unwrap();
        assert_eq!(len, 13);
        drop(fd);
        assert_eq!(fs::read_dir(tmp.path()).unwrap().count(), 0);
    }

    #[test]
    fn rendered_xkb_has_no_virtual_modifiers_and_compiles_cleanly() {
        use std::collections::HashSet;
        use std::io::Read;
        use std::process::{Command, Stdio};

        let mut km = KeymapState::new();
        let _ = km.resolve_char('ç').unwrap();
        let raw = km.render_xkb_v1();
        assert!(raw.ends_with(b"\0"));
        let xkb = std::str::from_utf8(&raw[..raw.len() - 1]).unwrap();
        assert!(!xkb.contains("virtual_modifiers"));

        let mut seen_ev = HashSet::new();
        let mut seen_names = HashSet::new();
        for &(ev, name) in BASE_KEYCODE_NAMES {
            assert!(name.len() <= 4, "XKB keycode name too long: {name}");
            assert!(seen_ev.insert(ev), "duplicate evdev {ev}");
            assert!(seen_names.insert(name), "duplicate keycode name {name}");
        }
        assert!(xkb.contains("<D183>"));
        assert!(!xkb.contains("DYN"));
        let mut seen_syms = HashSet::new();
        for &(name, _) in BASE_SYMBOLS {
            assert!(seen_syms.insert(name), "duplicate symbol entry {name}");
            assert!(seen_names.contains(name), "symbol references unknown keycode {name}");
        }

        if !Path::new("/usr/bin/xkbcomp").is_file() {
            return;
        }
        let tmp = tempfile::tempdir().unwrap();
        let out_xkm = tmp.path().join("test.xkm");
        let mut child = Command::new("/usr/bin/xkbcomp")
            .args(["-w", "10", "-xkm", "-"])
            .arg(&out_xkm)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child.stdin.take().unwrap().write_all(xkb.as_bytes()).unwrap();
        let mut stderr = String::new();
        child.stderr.take().unwrap().read_to_string(&mut stderr).unwrap();
        let status = child.wait().unwrap();
        assert!(status.success(), "xkbcomp failed: {stderr}");
        assert!(stderr.trim().is_empty(), "xkbcomp emitted warnings: {stderr}");

        // Also round-trip via `xkbcomp -w 10 -xkb - -` -> `xkbcomp -w 10 -xkm -` to mirror Hyprland -> Xwayland.
        let mut c1 = Command::new("/usr/bin/xkbcomp")
            .args(["-w", "10", "-xkb", "-", "-"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        c1.stdin.take().unwrap().write_all(xkb.as_bytes()).unwrap();
        let mut xkb_out = Vec::new();
        c1.stdout.take().unwrap().read_to_end(&mut xkb_out).unwrap();
        let mut e1 = String::new();
        c1.stderr.take().unwrap().read_to_string(&mut e1).unwrap();
        assert!(c1.wait().unwrap().success(), "xkbcomp -xkb failed: {e1}");
        assert!(e1.trim().is_empty(), "xkbcomp -xkb emitted warnings: {e1}");
        let roundtrip_txt = std::str::from_utf8(&xkb_out).unwrap();
        assert!(!roundtrip_txt.contains("virtual_modifiers"), "unexpected virtual_modifiers in roundtrip:\n{roundtrip_txt}");

        let out_xkm2 = tmp.path().join("test2.xkm");
        let mut c2 = Command::new("/usr/bin/xkbcomp")
            .args(["-w", "10", "-xkm", "-"])
            .arg(&out_xkm2)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        c2.stdin.take().unwrap().write_all(&xkb_out).unwrap();
        let mut e2 = String::new();
        c2.stderr.take().unwrap().read_to_string(&mut e2).unwrap();
        assert!(c2.wait().unwrap().success(), "xkbcomp roundtrip failed: {e2}");
        assert!(e2.trim().is_empty(), "xkbcomp roundtrip warnings: {e2}");
    }
}
