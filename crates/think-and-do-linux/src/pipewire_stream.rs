//! Background PipeWire SHM video capture thread (newest-frame slot only) + fake source.

use crate::frame_codec::{encode_frame_within_cap, EncodedFrame, RawPixelFormat};
use crate::portal_rules::StreamBounds;
use crate::protocol::now_ms;
#[cfg(feature = "pipewire")]
use std::sync::Arc;
#[cfg(feature = "pipewire")]
use std::sync::{Condvar, Mutex};
#[cfg(feature = "pipewire")]
use std::time::Duration;

#[cfg(feature = "pipewire")]
#[derive(Debug, Clone)]
pub struct RawFrame {
    pub width: u32,
    pub height: u32,
    pub stride: usize,
    pub format: RawPixelFormat,
    pub data: Vec<u8>,
    pub captured_ms: u64,
}

#[cfg(feature = "pipewire")]
#[derive(Default)]
pub struct LatestFrameSlot {
    inner: Mutex<Option<RawFrame>>,
    ready: Condvar,
}

#[cfg(feature = "pipewire")]
impl LatestFrameSlot {
    pub fn store(&self, frame: RawFrame) {
        if let Ok(mut guard) = self.inner.lock() {
            *guard = Some(frame);
            self.ready.notify_all();
        }
    }

    pub fn wait_first(&self, timeout: Duration) -> Option<RawFrame> {
        let guard = self.inner.lock().ok()?;
        if let Some(ref f) = *guard {
            return Some(f.clone());
        }
        let (guard, _) = self.ready.wait_timeout(guard, timeout).ok()?;
        guard.clone()
    }

    pub fn latest(&self) -> Option<RawFrame> {
        self.inner.lock().ok().and_then(|g| g.clone())
    }
}

pub trait FrameSource: Send {
    fn encode_latest(&self, max_frame_width: u32, quality: u8) -> Result<EncodedFrame, String>;
    #[allow(dead_code)]
    fn raw_dims(&self) -> (u32, u32);
    fn current_bounds(&self) -> Option<StreamBounds> {
        None
    }
}

/// Deterministic in-memory frame generator for `--fake` mode and tests.
pub struct FakeFrameSource {
    width: u32,
    height: u32,
}

impl FakeFrameSource {
    pub fn new(width: u32, height: u32) -> Self {
        Self { width, height }
    }
}

impl FrameSource for FakeFrameSource {
    fn encode_latest(&self, max_frame_width: u32, quality: u8) -> Result<EncodedFrame, String> {
        let stride = (self.width as usize) * 4;
        let mut buf = vec![0u8; stride * (self.height as usize)];
        for y in 0..self.height as usize {
            for x in 0..self.width as usize {
                let off = y * stride + x * 4;
                buf[off] = ((x * 255) / self.width.max(1) as usize) as u8;
                buf[off + 1] = ((y * 255) / self.height.max(1) as usize) as u8;
                buf[off + 2] = 64;
                buf[off + 3] = 255;
            }
        }
        encode_frame_within_cap(
            &buf,
            self.width,
            self.height,
            stride,
            RawPixelFormat::Bgrx,
            max_frame_width,
            quality,
            now_ms(),
        )
        .map_err(|e| e.to_string())
    }

    fn raw_dims(&self) -> (u32, u32) {
        (self.width, self.height)
    }
}

#[cfg(feature = "pipewire")]
mod pw_impl {
    use super::*;
    use pipewire as pw;
    use pw::properties::properties;
    use pw::spa;
    use spa::param::video::{VideoFormat, VideoInfoRaw};
    use spa::pod::serialize::PodSerializer;
    use spa::pod::{Object, Pod, Property, Value};
    use spa::utils::{Choice, ChoiceEnum, ChoiceFlags, Direction, Fraction, Id, Rectangle, SpaTypes};
    use std::io::Cursor;
    use std::os::unix::io::OwnedFd;
    use std::thread::{self, JoinHandle};

    #[derive(Default)]
    struct StreamUserData {
        format: Option<RawPixelFormat>,
        width: u32,
        height: u32,
    }

    pub struct PipeWireCapture {
        slot: Arc<LatestFrameSlot>,
        stop_tx: Option<pw::channel::Sender<()>>,
        handle: Option<JoinHandle<()>>,
        initial_dims: (u32, u32),
    }

    impl PipeWireCapture {
        pub fn start(
            pw_fd: OwnedFd,
            node_id: u32,
            first_frame_timeout: Duration,
        ) -> Result<Self, String> {
            let slot = Arc::new(LatestFrameSlot::default());
            let slot_bg = Arc::clone(&slot);
            let (stop_tx, stop_rx) = pw::channel::channel::<()>();
            let (err_tx, err_rx) = std::sync::mpsc::channel::<String>();

            let handle = thread::Builder::new()
                .name("tad-pipewire".to_string())
                .spawn(move || {
                    pw::init();
                    let mainloop = match pw::main_loop::MainLoopRc::new(None) {
                        Ok(ml) => ml,
                        Err(e) => {
                            let _ = err_tx.send(format!("pipewire mainloop: {e}"));
                            return;
                        }
                    };
                    let context = match pw::context::ContextRc::new(&mainloop, None) {
                        Ok(ctx) => ctx,
                        Err(e) => {
                            let _ = err_tx.send(format!("pipewire context: {e}"));
                            return;
                        }
                    };
                    let core = match context.connect_fd_rc(pw_fd, None) {
                        Ok(c) => c,
                        Err(e) => {
                            let _ = err_tx.send(format!("pipewire connect_fd: {e}"));
                            return;
                        }
                    };

                    let ml_weak = mainloop.downgrade();
                    let _attached = stop_rx.attach(mainloop.loop_(), move |_| {
                        if let Some(ml) = ml_weak.upgrade() {
                            ml.quit();
                        }
                    });

                    let props = properties! {
                        *pw::keys::MEDIA_TYPE => "Video",
                        *pw::keys::MEDIA_CATEGORY => "Capture",
                        *pw::keys::MEDIA_ROLE => "Screen",
                    };
                    let stream = match pw::stream::StreamBox::new(&core, "think-and-do-capture", props) {
                        Ok(s) => s,
                        Err(e) => {
                            let _ = err_tx.send(format!("pipewire stream: {e}"));
                            return;
                        }
                    };

                    let slot_cb = Arc::clone(&slot_bg);
                    let _listener = stream
                        .add_local_listener_with_user_data(StreamUserData::default())
                        .param_changed(|_stream, data, id, param| {
                            if id != spa::param::ParamType::Format.as_raw() {
                                return;
                            }
                            let Some(pod) = param else { return };
                            let mut info = VideoInfoRaw::new();
                            if info.parse(pod).is_ok() {
                                data.format = match info.format() {
                                    VideoFormat::BGRx => Some(RawPixelFormat::Bgrx),
                                    VideoFormat::BGRA => Some(RawPixelFormat::Bgra),
                                    VideoFormat::RGBx => Some(RawPixelFormat::Rgbx),
                                    VideoFormat::RGBA => Some(RawPixelFormat::Rgba),
                                    _ => None,
                                };
                                let size = info.size();
                                data.width = size.width;
                                data.height = size.height;
                            }
                        })
                        .process(move |stream, data| {
                            let Some(mut buf) = stream.dequeue_buffer() else { return };
                            let (Some(fmt), true) = (data.format, data.width > 0 && data.height > 0) else {
                                return;
                            };
                            let datas = buf.datas_mut();
                            if datas.is_empty() {
                                return;
                            }
                            let d = &mut datas[0];
                            let chunk = d.chunk();
                            let offset = chunk.offset() as usize;
                            let size = chunk.size() as usize;
                            let stride = chunk.stride() as usize;
                            if size == 0 || stride == 0 {
                                return;
                            }
                            if let Some(slice) = d.data() {
                                if offset + size <= slice.len() {
                                    slot_cb.store(RawFrame {
                                        width: data.width,
                                        height: data.height,
                                        stride,
                                        format: fmt,
                                        data: slice[offset..offset + size].to_vec(),
                                        captured_ms: now_ms(),
                                    });
                                }
                            }
                        })
                        .register();

                    let mut pod_buf = Vec::new();
                    let obj = Object {
                        type_: SpaTypes::ObjectParamFormat.as_raw(),
                        id: spa::param::ParamType::EnumFormat.as_raw(),
                        properties: vec![
                            Property::new(
                                spa::param::format::FormatProperties::MediaType.as_raw(),
                                Value::Id(Id(spa::param::format::MediaType::Video.as_raw())),
                            ),
                            Property::new(
                                spa::param::format::FormatProperties::MediaSubtype.as_raw(),
                                Value::Id(Id(spa::param::format::MediaSubtype::Raw.as_raw())),
                            ),
                            Property::new(
                                spa::param::format::FormatProperties::VideoFormat.as_raw(),
                                Value::Choice(ChoiceValue::Id(Choice(
                                    ChoiceFlags::empty(),
                                    ChoiceEnum::Enum {
                                        default: Id(VideoFormat::BGRx.as_raw()),
                                        alternatives: vec![
                                            Id(VideoFormat::BGRx.as_raw()),
                                            Id(VideoFormat::BGRA.as_raw()),
                                            Id(VideoFormat::RGBx.as_raw()),
                                            Id(VideoFormat::RGBA.as_raw()),
                                        ],
                                    },
                                ))),
                            ),
                            Property::new(
                                spa::param::format::FormatProperties::VideoSize.as_raw(),
                                Value::Choice(ChoiceValue::Rectangle(Choice(
                                    ChoiceFlags::empty(),
                                    ChoiceEnum::Range {
                                        default: Rectangle {
                                            width: 1280,
                                            height: 832,
                                        },
                                        min: Rectangle { width: 1, height: 1 },
                                        max: Rectangle {
                                            width: 4096,
                                            height: 4096,
                                        },
                                    },
                                ))),
                            ),
                            Property::new(
                                spa::param::format::FormatProperties::VideoFramerate.as_raw(),
                                Value::Choice(ChoiceValue::Fraction(Choice(
                                    ChoiceFlags::empty(),
                                    ChoiceEnum::Range {
                                        default: Fraction { num: 5, denom: 1 },
                                        min: Fraction { num: 0, denom: 1 },
                                        max: Fraction { num: 30, denom: 1 },
                                    },
                                ))),
                            ),
                        ],
                    };
                    use spa::pod::ChoiceValue;
                    if PodSerializer::serialize(Cursor::new(&mut pod_buf), &Value::Object(obj)).is_err()
                    {
                        let _ = err_tx.send("failed to serialize PipeWire format pod".to_string());
                        return;
                    }
                    let pod = match Pod::from_bytes(&pod_buf) {
                        Some(p) => p,
                        None => {
                            let _ = err_tx.send("invalid serialized PipeWire format pod".to_string());
                            return;
                        }
                    };
                    let mut params = [pod];
                    let flags = pw::stream::StreamFlags::AUTOCONNECT
                        | pw::stream::StreamFlags::MAP_BUFFERS;
                    if let Err(e) = stream.connect(Direction::Input, Some(node_id), flags, &mut params)
                    {
                        let _ = err_tx.send(format!("pipewire stream connect: {e}"));
                        return;
                    }
                    drop(err_tx);
                    mainloop.run();
                })
                .map_err(|e| format!("spawn pipewire thread: {e}"))?;

            let first = slot.wait_first(first_frame_timeout);
            if let Ok(err) = err_rx.try_recv() {
                let _ = stop_tx.send(());
                let _ = handle.join();
                return Err(err);
            }
            let Some(frame) = first else {
                let _ = stop_tx.send(());
                let _ = handle.join();
                return Err("timed out waiting 5s for first PipeWire frame".to_string());
            };
            let initial_dims = (frame.width, frame.height);
            Ok(Self {
                slot,
                stop_tx: Some(stop_tx),
                handle: Some(handle),
                initial_dims,
            })
        }
    }

    impl FrameSource for PipeWireCapture {
        fn encode_latest(&self, max_frame_width: u32, quality: u8) -> Result<EncodedFrame, String> {
            let raw = self
                .slot
                .latest()
                .ok_or_else(|| "no PipeWire frame available".to_string())?;
            encode_frame_within_cap(
                &raw.data,
                raw.width,
                raw.height,
                raw.stride,
                raw.format,
                max_frame_width,
                quality,
                raw.captured_ms,
            )
            .map_err(|e| e.to_string())
        }

        fn raw_dims(&self) -> (u32, u32) {
            self.slot
                .latest()
                .map(|f| (f.width, f.height))
                .unwrap_or(self.initial_dims)
        }
    }

    impl Drop for PipeWireCapture {
        fn drop(&mut self) {
            if let Some(tx) = self.stop_tx.take() {
                let _ = tx.send(());
            }
            if let Some(handle) = self.handle.take() {
                let _ = handle.join();
            }
        }
    }
}

#[cfg(feature = "pipewire")]
pub use pw_impl::PipeWireCapture;
