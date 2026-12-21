//! Think and Do — Wayland-only Linux desktop host binary (`tad.ipc/1`).

mod frame_codec;
mod grim_capture;
mod host;
mod hyprland;
mod keymap;
mod overlay;
mod pipewire_stream;
mod portal_rules;
mod portals;
mod protocol;
mod wl_input;

fn main() {
    std::process::exit(host::run_cli(std::env::args()));
}
