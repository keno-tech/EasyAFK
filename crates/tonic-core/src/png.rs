//! Minimal RGBA8 PNG encoding for CPU-frame screenshots.
//!
//! Screenshots come out of GL in bottom-up rows; [`flip_vertical_rgba`] turns
//! them into ordinary top-down RGBA, and [`encode_rgba_png`] writes a standard
//! 8-bit RGBA PNG using the pure-Rust deflate implementation already in the
//! dependency tree (`miniz_oxide`, via `zip`/`flate2`) for IDAT compression.
//! No image crate or FFI is pulled into the safe control-plane crate.

use std::collections::HashSet;

const PNG_SIGNATURE: [u8; 8] = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
const MAX_PNG_DIMENSION: u32 = 16384;

/// Summary of a validated RGBA8 PNG screenshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PngStats {
    pub width: u32,
    pub height: u32,
    pub bytes: u64,
    pub pixels: u64,
    pub distinct_colors: u64,
    pub non_zero_pixels: u64,
}

fn pixel_len(width: usize, height: usize) -> Result<usize, String> {
    if width == 0 || height == 0 {
        return Err(format!(
            "PNG dimensions must be positive, got {width}x{height}"
        ));
    }
    if width > u32::MAX as usize || height > u32::MAX as usize {
        return Err(format!(
            "PNG dimensions exceed the 32-bit PNG header limit: {width}x{height}"
        ));
    }
    width
        .checked_mul(height)
        .and_then(|pixels| pixels.checked_mul(4))
        .ok_or_else(|| format!("PNG pixel buffer size overflows for {width}x{height}"))
}

/// Flip RGBA8 rows from GL's bottom-up order to image top-down order.
pub fn flip_vertical_rgba(
    width: usize,
    height: usize,
    bottom_up: &[u8],
) -> Result<Vec<u8>, String> {
    let expected = pixel_len(width, height)?;
    if bottom_up.len() != expected {
        return Err(format!(
            "RGBA buffer is {} bytes, expected {expected} for {width}x{height}",
            bottom_up.len()
        ));
    }
    let row_bytes = width * 4;
    let mut out = vec![0u8; expected];
    for y in 0..height {
        let src = (height - 1 - y) * row_bytes;
        let dst = y * row_bytes;
        out[dst..dst + row_bytes].copy_from_slice(&bottom_up[src..src + row_bytes]);
    }
    Ok(out)
}

use crc32fast::hash as crc32;

fn write_chunk(out: &mut Vec<u8>, kind: &[u8; 4], data: &[u8]) -> Result<(), String> {
    let len = u32::try_from(data.len())
        .map_err(|_| format!("PNG chunk {:?} is too large", String::from_utf8_lossy(kind)))?;
    out.extend_from_slice(&len.to_be_bytes());
    let crc_start = out.len();
    out.extend_from_slice(kind);
    out.extend_from_slice(data);
    let crc = crc32(&out[crc_start..]);
    out.extend_from_slice(&crc.to_be_bytes());
    Ok(())
}

/// Encode top-down tightly packed RGBA8 pixels as a PNG (bit depth 8, color
/// type 6, filter 0 per scanline).
pub fn encode_rgba_png(width: usize, height: usize, rgba: &[u8]) -> Result<Vec<u8>, String> {
    encode_rows(width, height, rgba, false)
}

fn encode_rows(
    width: usize,
    height: usize,
    rgba: &[u8],
    bottom_up: bool,
) -> Result<Vec<u8>, String> {
    let expected = pixel_len(width, height)?;
    if rgba.len() != expected {
        return Err(format!(
            "RGBA buffer is {} bytes, expected {expected} for {width}x{height}",
            rgba.len()
        ));
    }
    let row_bytes = width * 4;
    let scanline_len = height
        .checked_mul(row_bytes + 1)
        .ok_or_else(|| format!("PNG scanline buffer overflows for {width}x{height}"))?;
    let mut scanlines = Vec::with_capacity(scanline_len);
    for y in 0..height {
        let start = if bottom_up { height - 1 - y } else { y } * row_bytes;
        let row = &rgba[start..start + row_bytes];
        if bottom_up && y > 0 {
            // PNG Up filter. Adjacent rows often share most channels in a game frame.
            scanlines.push(2);
            let prev = &rgba[start + row_bytes..start + 2 * row_bytes];
            scanlines.extend(row.iter().zip(prev).map(|(a, b)| a.wrapping_sub(*b)));
        } else {
            scanlines.push(0);
            scanlines.extend_from_slice(row);
        }
    }
    let compressed =
        miniz_oxide::deflate::compress_to_vec_zlib(&scanlines, if bottom_up { 1 } else { 6 });

    let mut out = Vec::with_capacity(8 + 25 + 12 + compressed.len() + 12);
    out.extend_from_slice(&PNG_SIGNATURE);
    let mut ihdr = [0u8; 13];
    ihdr[..4].copy_from_slice(&(width as u32).to_be_bytes());
    ihdr[4..8].copy_from_slice(&(height as u32).to_be_bytes());
    ihdr[8] = 8; // bit depth
    ihdr[9] = 6; // color type RGBA
    ihdr[10] = 0; // compression method
    ihdr[11] = 0; // filter method
    ihdr[12] = 0; // interlace method
    write_chunk(&mut out, b"IHDR", &ihdr)?;
    write_chunk(&mut out, b"IDAT", &compressed)?;
    write_chunk(&mut out, b"IEND", &[])?;
    Ok(out)
}

/// Inspect an RGBA8 PNG: verify the signature, every chunk CRC, IHDR
/// dimensions/format, zlib inflation and None or Up scanline filters, and
/// report pixel/colour statistics.
///
/// This is intended for Tonic's own local owner-only screenshots, not
/// untrusted input. Inflated output is capped at the expected scanline size,
/// but callers must not treat this parser as a hardened decoder for
/// arbitrary files.
pub fn inspect_rgba_png(bytes: &[u8]) -> Result<PngStats, String> {
    if !bytes.starts_with(&PNG_SIGNATURE) {
        return Err("not a PNG: signature mismatch".into());
    }
    let mut offset = PNG_SIGNATURE.len();
    let mut width = 0u32;
    let mut height = 0u32;
    let mut have_ihdr = false;
    let mut have_idat = false;
    let mut have_iend = false;
    let mut idat = Vec::new();
    while offset < bytes.len() {
        if bytes.len() - offset < 12 {
            return Err("truncated PNG chunk header".into());
        }
        let len = u32::from_be_bytes(bytes[offset..offset + 4].try_into().unwrap()) as usize;
        let kind = &bytes[offset + 4..offset + 8];
        let data_start = offset + 8;
        let data_end = data_start
            .checked_add(len)
            .ok_or_else(|| "PNG chunk length overflow".to_string())?;
        let crc_end = data_end
            .checked_add(4)
            .ok_or_else(|| "PNG chunk length overflow".to_string())?;
        if crc_end > bytes.len() {
            return Err("truncated PNG chunk".into());
        }
        let data = &bytes[data_start..data_end];
        let stored_crc = u32::from_be_bytes(bytes[data_end..crc_end].try_into().unwrap());
        let actual_crc = crc32(&bytes[offset + 4..data_end]);
        if stored_crc != actual_crc {
            return Err(format!(
                "PNG chunk {} CRC mismatch",
                String::from_utf8_lossy(kind)
            ));
        }
        match kind {
            [b'I', b'H', b'D', b'R'] => {
                if have_ihdr {
                    return Err("duplicate PNG IHDR".into());
                }
                if len != 13 {
                    return Err(format!("PNG IHDR is {len} bytes, expected 13"));
                }
                width = u32::from_be_bytes(data[0..4].try_into().unwrap());
                height = u32::from_be_bytes(data[4..8].try_into().unwrap());
                if width == 0 || height == 0 {
                    return Err(format!(
                        "PNG dimensions must be positive, got {width}x{height}"
                    ));
                }
                if width > MAX_PNG_DIMENSION || height > MAX_PNG_DIMENSION {
                    return Err(format!(
                        "PNG dimensions {width}x{height} exceed {MAX_PNG_DIMENSION}"
                    ));
                }
                if data[8] != 8 || data[9] != 6 || data[10] != 0 || data[11] != 0 || data[12] != 0 {
                    return Err(format!(
                        "unsupported PNG format: bit depth {}, color type {}, compression/filter/interlace {:?}",
                        data[8],
                        data[9],
                        &data[10..13]
                    ));
                }
                have_ihdr = true;
            }
            [b'I', b'D', b'A', b'T'] => {
                if !have_ihdr {
                    return Err("PNG IDAT before IHDR".into());
                }
                have_idat = true;
                idat.extend_from_slice(data);
            }
            [b'I', b'E', b'N', b'D'] => {
                if len != 0 {
                    return Err("PNG IEND is not empty".into());
                }
                have_iend = true;
                offset = crc_end;
                break;
            }
            _ => {
                if !have_ihdr {
                    return Err("PNG chunk before IHDR".into());
                }
            }
        }
        offset = crc_end;
    }
    if offset != bytes.len() {
        return Err("trailing data after PNG IEND".into());
    }
    if !have_ihdr || !have_idat || !have_iend {
        return Err("PNG is missing IHDR, IDAT or IEND".into());
    }
    let pixels_u64 = u64::from(width) * u64::from(height);
    let row_bytes = (width as usize)
        .checked_mul(4)
        .ok_or_else(|| "PNG row size overflow".to_string())?;
    let scanline_len = row_bytes
        .checked_add(1)
        .and_then(|row| (height as usize).checked_mul(row))
        .ok_or_else(|| "PNG scanline buffer size overflow".to_string())?;
    let mut raw = miniz_oxide::inflate::decompress_to_vec_zlib_with_limit(&idat, scanline_len)
        .map_err(|err| {
            if err.status == miniz_oxide::inflate::TINFLStatus::HasMoreOutput {
                "PNG IDAT zlib inflate exceeded scanline size".to_string()
            } else {
                "PNG IDAT zlib inflate failed".to_string()
            }
        })?;
    if raw.len() != scanline_len {
        return Err(format!(
            "PNG scanline data is {} bytes, expected {scanline_len}",
            raw.len()
        ));
    }
    let mut distinct: HashSet<u32> = HashSet::new();
    let mut non_zero = 0u64;
    let mut row_start = 0usize;
    for _ in 0..height {
        if raw[row_start] == 2 {
            if row_start > 0 {
                let (above, current) = raw.split_at_mut(row_start);
                let prev = &above[above.len() - row_bytes..];
                for (byte, up) in current[1..=row_bytes].iter_mut().zip(prev) {
                    *byte = byte.wrapping_add(*up);
                }
            }
        } else if raw[row_start] != 0 {
            return Err(format!(
                "unsupported PNG scanline filter {}",
                raw[row_start]
            ));
        }
        let row = &raw[row_start + 1..row_start + 1 + row_bytes];
        for px in row.chunks_exact(4) {
            let rgba = u32::from_be_bytes([px[0], px[1], px[2], px[3]]);
            distinct.insert(rgba);
            if rgba != 0 {
                non_zero += 1;
            }
        }
        row_start += 1 + row_bytes;
    }
    Ok(PngStats {
        width,
        height,
        bytes: bytes.len() as u64,
        pixels: pixels_u64,
        distinct_colors: distinct.len() as u64,
        non_zero_pixels: non_zero,
    })
}

/// Validate a Tonic RGBA8 PNG screenshot and reject blank or solid images.
///
/// Intended for Tonic's own local owner-only screenshots (not untrusted
/// input); see [`inspect_rgba_png`] for the parser's limits.
pub fn validate_rgba_png(bytes: &[u8]) -> Result<PngStats, String> {
    let stats = inspect_rgba_png(bytes)?;
    if stats.non_zero_pixels == 0 {
        return Err("screenshot pixels are all zero".into());
    }
    if stats.distinct_colors <= 1 {
        return Err(format!(
            "screenshot pixels are all identical ({} color)",
            stats.distinct_colors
        ));
    }
    Ok(stats)
}

/// Flip bottom-up RGBA8 to top-down and encode it as PNG.
pub fn encode_bottom_up_rgba_png(
    width: usize,
    height: usize,
    bottom_up_rgba: &[u8],
) -> Result<Vec<u8>, String> {
    encode_rows(width, height, bottom_up_rgba, true)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn zlib_uncompress(input: &[u8], expected_len: usize) -> Vec<u8> {
        let out = miniz_oxide::inflate::decompress_to_vec_zlib(input)
            .expect("miniz_oxide decompress_to_vec_zlib failed");
        assert_eq!(out.len(), expected_len);
        out
    }

    #[test]
    fn flips_bottom_up_rows_to_top_down() {
        // 2x3 image, bottom-up: row 0 = bottom (C), row 1 = middle (B), row 2 = top (A).
        let mut bottom_up = Vec::new();
        for tag in *b"CBA" {
            for _ in 0..2 {
                bottom_up.extend_from_slice(&[tag, tag, tag, 0xff]);
            }
        }
        let top_down = flip_vertical_rgba(2, 3, &bottom_up).unwrap();
        let tags: Vec<u8> = top_down.chunks_exact(8).map(|row| row[0]).collect();
        assert_eq!(tags, vec![b'A', b'B', b'C']);
        assert_eq!(&top_down[0..4], [b'A', b'A', b'A', 0xff].as_slice());
        assert_eq!(&top_down[16..20], [b'C', b'C', b'C', 0xff].as_slice());
    }

    #[test]
    fn encodes_valid_png_with_crcs_and_top_down_pixels() {
        assert_eq!(crc32(b"123456789"), 0xcbf4_3926);
        // 2x2 bottom-up: bottom row red/green, top row blue/white.
        let bottom_up = [
            0xff, 0x00, 0x00, 0xff, 0x00, 0xff, 0x00, 0xff, // bottom (row 0)
            0x00, 0x00, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, // top (row 1)
        ];
        let png = encode_bottom_up_rgba_png(2, 2, &bottom_up).unwrap();
        assert_eq!(&png[..8], &PNG_SIGNATURE[..]);

        let mut offset = 8;
        let mut chunks = Vec::new();
        let mut idat = Vec::new();
        while offset < png.len() {
            let len = u32::from_be_bytes(png[offset..offset + 4].try_into().unwrap()) as usize;
            let kind: [u8; 4] = png[offset + 4..offset + 8].try_into().unwrap();
            let data = &png[offset + 8..offset + 8 + len];
            let crc_stored =
                u32::from_be_bytes(png[offset + 8 + len..offset + 12 + len].try_into().unwrap());
            let crc_calc = crc32(&png[offset + 4..offset + 8 + len]);
            assert_eq!(crc_calc, crc_stored, "CRC mismatch for {:?}", kind);
            if &kind == b"IDAT" {
                idat.extend_from_slice(data);
            }
            chunks.push((kind, data.to_vec()));
            offset += 12 + len;
        }
        assert_eq!(offset, png.len());
        assert_eq!(
            chunks.iter().map(|(k, _)| *k).collect::<Vec<_>>(),
            vec![*b"IHDR", *b"IDAT", *b"IEND"]
        );

        let ihdr = &chunks[0].1;
        assert_eq!(u32::from_be_bytes(ihdr[0..4].try_into().unwrap()), 2);
        assert_eq!(u32::from_be_bytes(ihdr[4..8].try_into().unwrap()), 2);
        assert_eq!(&ihdr[8..13], &[8, 6, 0, 0, 0]);

        // First row is unfiltered. Second row uses the PNG Up filter.
        let raw = zlib_uncompress(&idat, 2 * (1 + 2 * 4));
        assert_eq!(raw[0], 0);
        assert_eq!(
            &raw[1..9],
            &[0x00, 0x00, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]
        );
        assert_eq!(raw[9], 2);
        let raw = {
            let mut decoded = raw;
            for i in 10..18 {
                decoded[i] = decoded[i].wrapping_add(decoded[i - 9]);
            }
            decoded
        };
        assert_eq!(
            &raw[10..18],
            &[0xff, 0x00, 0x00, 0xff, 0x00, 0xff, 0x00, 0xff]
        );
    }

    #[test]
    fn rejects_bad_dimensions_and_buffer_lengths() {
        assert!(flip_vertical_rgba(0, 1, &[]).is_err());
        assert!(flip_vertical_rgba(1, 1, &[0; 3]).is_err());
        assert!(encode_rgba_png(1, 1, &[0; 3]).is_err());
        assert!(encode_rgba_png(0, 1, &[]).is_err());
        assert!(encode_bottom_up_rgba_png(1, 1, &[0; 5]).is_err());
    }

    #[test]
    fn inspects_real_pngs_and_rejects_blank_or_solid_screenshots() {
        let pixels = [
            0x10, 0x20, 0x30, 0xff, 0x40, 0x50, 0x60, 0xff, 0x70, 0x80, 0x90, 0xff, 0xa0, 0xb0,
            0xc0, 0xff,
        ];
        let png = encode_rgba_png(2, 2, &pixels).unwrap();
        let stats = validate_rgba_png(&png).unwrap();
        assert_eq!(stats.width, 2);
        assert_eq!(stats.height, 2);
        assert_eq!(stats.bytes, png.len() as u64);
        assert_eq!(stats.pixels, 4);
        assert_eq!(stats.distinct_colors, 4);
        assert_eq!(stats.non_zero_pixels, 4);

        let solid = encode_rgba_png(2, 2, &[0x7f; 16]).unwrap();
        assert!(validate_rgba_png(&solid).unwrap_err().contains("identical"));
        let blank = encode_rgba_png(2, 2, &[0; 16]).unwrap();
        assert!(validate_rgba_png(&blank).unwrap_err().contains("all zero"));

        assert!(inspect_rgba_png(&png[..8]).is_err());
        let mut bad_signature = png.clone();
        bad_signature[0] ^= 0xff;
        assert!(inspect_rgba_png(&bad_signature).is_err());
        let mut bad_crc = png.clone();
        let len = bad_crc.len();
        bad_crc[len - 1] ^= 0x01;
        assert!(inspect_rgba_png(&bad_crc).is_err());
        let mut trailing = png.clone();
        trailing.push(0);
        assert!(inspect_rgba_png(&trailing).is_err());
    }

    #[test]
    fn inflate_limit_rejects_data_larger_than_scanlines() {
        // A valid 2x2 PNG relabelled as 1x1: the IDAT stream inflates to more
        // bytes than a 1x1 RGBA scanline needs, so the capped inflater rejects it.
        let mut png = encode_rgba_png(
            2,
            2,
            &[
                0x10, 0x20, 0x30, 0xff, 0x40, 0x50, 0x60, 0xff, 0x70, 0x80, 0x90, 0xff, 0xa0, 0xb0,
                0xc0, 0xff,
            ],
        )
        .unwrap();
        png[16..20].copy_from_slice(&1u32.to_be_bytes());
        png[20..24].copy_from_slice(&1u32.to_be_bytes());
        let crc = crc32(&png[12..29]);
        png[29..33].copy_from_slice(&crc.to_be_bytes());
        let err = inspect_rgba_png(&png).unwrap_err();
        assert!(
            err.contains("exceeded scanline size"),
            "unexpected error: {err}"
        );
    }
}

#[test]
#[ignore = "manual 720p capture benchmark"]
fn bench_preview_png() {
    let mut pixels = Vec::new();
    for y in 0..720usize {
        for x in 0..1280usize {
            pixels.extend_from_slice(&[(x / 4) as u8, (y / 3) as u8, ((x ^ y) / 8) as u8, 255]);
        }
    }
    println!("720p gradient");
    time_preview(&pixels);
    // Deterministic high-entropy stress case. Keep alpha opaque.
    let mut seed = 42u32;
    for pixel in pixels.chunks_exact_mut(4) {
        seed ^= seed << 13;
        seed ^= seed >> 17;
        seed ^= seed << 5;
        pixel[..3].copy_from_slice(&seed.to_le_bytes()[..3]);
    }
    println!("720p noise");
    time_preview(&pixels);
}

#[cfg(test)]
fn time_preview(pixels: &[u8]) {
    let mut times = Vec::new();
    for i in 0..21 {
        let start = std::time::Instant::now();
        let png = encode_bottom_up_rgba_png(1280, 720, pixels).unwrap();
        let elapsed = start.elapsed();
        if i == 0 {
            println!("PNG bytes {}", png.len());
            inspect_rgba_png(&png).unwrap();
        } else {
            times.push(elapsed);
        }
    }
    times.sort();
    println!(
        "PNG median {:?} p95 {:?}",
        (times[9] + times[10]) / 2,
        times[18]
    );
}
