//! Stride-safe raw pixel conversion, integer area downscaling, and in-memory JPEG encoding.

use crate::protocol::MAX_JPEG_BYTES;
use jpeg_encoder::{ColorType, Encoder};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[cfg_attr(not(feature = "pipewire"), allow(dead_code))]
pub enum RawPixelFormat {
    Bgrx,
    Bgra,
    Rgbx,
    Rgba,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FrameError {
    InvalidDimensions,
    BufferTooShort,
    EncodeFailed(String),
    TooLarge(usize),
}

impl std::fmt::Display for FrameError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            FrameError::InvalidDimensions => write!(f, "invalid frame dimensions"),
            FrameError::BufferTooShort => write!(f, "raw frame buffer shorter than stride*height"),
            FrameError::EncodeFailed(m) => write!(f, "JPEG encode failed: {m}"),
            FrameError::TooLarge(n) => write!(f, "encoded JPEG ({n} bytes) exceeds cap"),
        }
    }
}

impl std::error::Error for FrameError {}

#[derive(Debug, Clone)]
pub struct EncodedFrame {
    pub width: u32,
    pub height: u32,
    #[cfg_attr(not(test), allow(dead_code))]
    pub quality: u8,
    pub captured_ms: u64,
    pub jpeg: Vec<u8>,
}

/// Convert packed 32-bit raw pixels (`BGRx`/`BGRA`/`RGBx`/`RGBA`) to tightly packed RGB24.
pub fn convert_to_rgb(
    src: &[u8],
    width: u32,
    height: u32,
    stride: usize,
    format: RawPixelFormat,
) -> Result<Vec<u8>, FrameError> {
    if width == 0 || height == 0 || width > 16_384 || height > 16_384 {
        return Err(FrameError::InvalidDimensions);
    }
    let w = width as usize;
    let h = height as usize;
    let row_bytes = w.checked_mul(4).ok_or(FrameError::InvalidDimensions)?;
    if stride < row_bytes {
        return Err(FrameError::BufferTooShort);
    }
    let required = (h - 1)
        .checked_mul(stride)
        .and_then(|v| v.checked_add(row_bytes))
        .ok_or(FrameError::BufferTooShort)?;
    if src.len() < required {
        return Err(FrameError::BufferTooShort);
    }

    let mut rgb = Vec::with_capacity(w * h * 3);
    let swap_rb = matches!(format, RawPixelFormat::Bgrx | RawPixelFormat::Bgra);
    for y in 0..h {
        let row_start = y * stride;
        let row = &src[row_start..row_start + row_bytes];
        if swap_rb {
            for px in row.chunks_exact(4) {
                rgb.push(px[2]);
                rgb.push(px[1]);
                rgb.push(px[0]);
            }
        } else {
            for px in row.chunks_exact(4) {
                rgb.push(px[0]);
                rgb.push(px[1]);
                rgb.push(px[2]);
            }
        }
    }
    Ok(rgb)
}

/// Downscale RGB24 using integer area averaging when `src_w > max_w`.
pub fn downscale_rgb_area(rgb: &[u8], src_w: u32, src_h: u32, max_w: u32) -> (Vec<u8>, u32, u32) {
    if src_w == 0 || src_h == 0 || max_w == 0 || src_w <= max_w {
        return (rgb.to_vec(), src_w, src_h);
    }
    let dst_w = max_w;
    let dst_h = ((src_h as u64 * dst_w as u64 + (src_w as u64 / 2)) / src_w as u64).max(1) as u32;
    let sw = src_w as usize;
    let sh = src_h as usize;
    let dw = dst_w as usize;
    let dh = dst_h as usize;

    let mut out = vec![0u8; dw * dh * 3];
    for dy in 0..dh {
        let y0 = dy * sh / dh;
        let y1 = (((dy + 1) * sh).div_ceil(dh)).min(sh).max(y0 + 1);
        for dx in 0..dw {
            let x0 = dx * sw / dw;
            let x1 = (((dx + 1) * sw).div_ceil(dw)).min(sw).max(x0 + 1);
            let mut r: u64 = 0;
            let mut g: u64 = 0;
            let mut b: u64 = 0;
            let mut count: u64 = 0;
            for sy in y0..y1 {
                let row_off = sy * sw * 3;
                for sx in x0..x1 {
                    let off = row_off + sx * 3;
                    r += rgb[off] as u64;
                    g += rgb[off + 1] as u64;
                    b += rgb[off + 2] as u64;
                    count += 1;
                }
            }
            let dst_off = (dy * dw + dx) * 3;
            out[dst_off] = (r / count) as u8;
            out[dst_off + 1] = (g / count) as u8;
            out[dst_off + 2] = (b / count) as u8;
        }
    }
    (out, dst_w, dst_h)
}

pub fn encode_jpeg_rgb(
    rgb: &[u8],
    width: u32,
    height: u32,
    quality: u8,
) -> Result<Vec<u8>, FrameError> {
    if width == 0 || height == 0 || width > u16::MAX as u32 || height > u16::MAX as u32 {
        return Err(FrameError::InvalidDimensions);
    }
    let expected = (width as usize) * (height as usize) * 3;
    if rgb.len() != expected {
        return Err(FrameError::BufferTooShort);
    }
    let mut buf = Vec::with_capacity((expected / 8).max(4096));
    let encoder = Encoder::new(&mut buf, quality.clamp(1, 100));
    encoder
        .encode(rgb, width as u16, height as u16, ColorType::Rgb)
        .map_err(|e| FrameError::EncodeFailed(e.to_string()))?;
    Ok(buf)
}

/// Extract exact `(width, height)` from a JPEG byte slice by scanning SOF markers without decoding pixels.
pub fn parse_jpeg_dimensions(jpeg: &[u8]) -> Result<(u32, u32), FrameError> {
    if jpeg.len() < 4 || jpeg[0] != 0xFF || jpeg[1] != 0xD8 {
        return Err(FrameError::InvalidDimensions);
    }
    let mut pos = 2usize;
    while pos < jpeg.len() {
        if jpeg[pos] != 0xFF {
            return Err(FrameError::InvalidDimensions);
        }
        while pos < jpeg.len() && jpeg[pos] == 0xFF {
            pos += 1;
        }
        if pos >= jpeg.len() {
            return Err(FrameError::InvalidDimensions);
        }
        let marker = jpeg[pos];
        pos += 1;

        match marker {
            // EOI or start of scan before any SOF frame header.
            0xD9 | 0xDA | 0x00 => return Err(FrameError::InvalidDimensions),
            // Standalone markers with no length field.
            0x01 | 0xD0..=0xD8 => continue,
            _ => {}
        }

        if pos + 2 > jpeg.len() {
            return Err(FrameError::InvalidDimensions);
        }
        let seg_len = u16::from_be_bytes([jpeg[pos], jpeg[pos + 1]]) as usize;
        if seg_len < 2 || pos + seg_len > jpeg.len() {
            return Err(FrameError::InvalidDimensions);
        }

        let is_sof = matches!(
            marker,
            0xC0 | 0xC1
                | 0xC2
                | 0xC3
                | 0xC5
                | 0xC6
                | 0xC7
                | 0xC9
                | 0xCA
                | 0xCB
                | 0xCD
                | 0xCE
                | 0xCF
        );
        if is_sof {
            if seg_len < 7 {
                return Err(FrameError::InvalidDimensions);
            }
            let height = u16::from_be_bytes([jpeg[pos + 3], jpeg[pos + 4]]) as u32;
            let width = u16::from_be_bytes([jpeg[pos + 5], jpeg[pos + 6]]) as u32;
            if width == 0 || height == 0 {
                return Err(FrameError::InvalidDimensions);
            }
            return Ok((width, height));
        }

        pos += seg_len;
    }
    Err(FrameError::InvalidDimensions)
}

/// Convert raw frame -> downscale to `max_frame_width` -> JPEG (`Q70`, fallback `Q55` for cap).
pub fn encode_frame_within_cap(
    src: &[u8],
    width: u32,
    height: u32,
    stride: usize,
    format: RawPixelFormat,
    max_frame_width: u32,
    quality: u8,
    captured_ms: u64,
) -> Result<EncodedFrame, FrameError> {
    let rgb = convert_to_rgb(src, width, height, stride, format)?;
    let (scaled, out_w, out_h) = downscale_rgb_area(&rgb, width, height, max_frame_width);
    let q_first = quality.clamp(40, 95);
    let jpeg = encode_jpeg_rgb(&scaled, out_w, out_h, q_first)?;
    if jpeg.len() <= MAX_JPEG_BYTES {
        return Ok(EncodedFrame {
            width: out_w,
            height: out_h,
            quality: q_first,
            captured_ms,
            jpeg,
        });
    }
    let fallback_q = q_first.min(55);
    let jpeg_low = encode_jpeg_rgb(&scaled, out_w, out_h, fallback_q)?;
    if jpeg_low.len() <= MAX_JPEG_BYTES {
        return Ok(EncodedFrame {
            width: out_w,
            height: out_h,
            quality: fallback_q,
            captured_ms,
            jpeg: jpeg_low,
        });
    }
    Err(FrameError::TooLarge(jpeg_low.len()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bgrx_stride_padding_and_short_buffer_rejection() {
        // 2x2 image with 4-byte padding per row (stride = 12)
        let src = vec![
            10, 20, 30, 255, 40, 50, 60, 255, 0xAA, 0xBB, 0xCC, 0xDD,
            70, 80, 90, 255, 1, 2, 3, 255, 0xAA, 0xBB, 0xCC, 0xDD,
        ];
        let rgb = convert_to_rgb(&src, 2, 2, 12, RawPixelFormat::Bgrx).unwrap();
        assert_eq!(rgb, vec![30, 20, 10, 60, 50, 40, 90, 80, 70, 3, 2, 1]);

        let short = &src[..19];
        assert_eq!(
            convert_to_rgb(short, 2, 2, 12, RawPixelFormat::Bgrx),
            Err(FrameError::BufferTooShort)
        );
    }

    #[test]
    fn rgbx_conversion_and_area_downscale() {
        let mut src = Vec::new();
        for _ in 0..4 {
            for x in 0..8u8 {
                src.extend_from_slice(&[x * 20, 100, 200, 255]);
            }
        }
        let encoded =
            encode_frame_within_cap(&src, 8, 4, 32, RawPixelFormat::Rgbx, 4, 70, 42).unwrap();
        assert_eq!(encoded.width, 4);
        assert_eq!(encoded.height, 2);
        assert_eq!(encoded.quality, 70);
        assert_eq!(encoded.captured_ms, 42);
        assert!(encoded.jpeg.starts_with(&[0xFF, 0xD8, 0xFF]));
    }

    #[test]
    fn parse_jpeg_dimensions_roundtrip_and_rejects_bad_inputs() {
        let rgb = vec![120u8; 64 * 37 * 3];
        let jpeg = encode_jpeg_rgb(&rgb, 64, 37, 70).unwrap();
        assert_eq!(parse_jpeg_dimensions(&jpeg), Ok((64, 37)));

        // Minimal SOF2 (progressive) header with APP0 marker before it.
        let progressive = [
            0xFF, 0xD8, // SOI
            0xFF, 0xE0, 0x00, 0x04, 0x00, 0x00, // APP0 (len 4)
            0xFF, 0xC2, 0x00, 0x0B, 0x08, 0x02, 0xD0, 0x05, 0x00, 0x01, 0x01, 0x11, 0x00,
        ];
        assert_eq!(parse_jpeg_dimensions(&progressive), Ok((1280, 720)));

        assert_eq!(parse_jpeg_dimensions(&[]), Err(FrameError::InvalidDimensions));
        assert_eq!(
            parse_jpeg_dimensions(&[0x00, 0x01, 0x02, 0x03]),
            Err(FrameError::InvalidDimensions)
        );
        assert_eq!(
            parse_jpeg_dimensions(&[0xFF, 0xD8, 0xFF, 0xC0, 0x00, 0x05, 0x08, 0x00, 0x01]),
            Err(FrameError::InvalidDimensions)
        );
        assert_eq!(
            parse_jpeg_dimensions(&[0xFF, 0xD8, 0xFF, 0xDA, 0x00, 0x02]),
            Err(FrameError::InvalidDimensions)
        );
        assert_eq!(
            parse_jpeg_dimensions(&jpeg[..8]),
            Err(FrameError::InvalidDimensions)
        );
    }
}
