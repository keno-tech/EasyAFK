//! Baseline JPEG encoding for the live view.
//!
//! A game frame as PNG is close to 1 MiB and takes tens of milliseconds to
//! compress, which limits a live view to a few frames per second. JPEG with
//! halved colour resolution is several times cheaper in both. Screenshots that
//! must be exact stay PNG.

/// Good enough that text stays sharp, small enough for 60 frames per second.
pub const LIVE_QUALITY: u8 = 82;

const ZIGZAG: [u8; 64] = [
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20,
    13, 6, 7, 14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59,
    52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63,
];

// Quantization and Huffman tables from ITU-T T.81, Annex K.
const LUMA_QUANT: [u8; 64] = [
    16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113,
    92, 49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99,
];
const CHROMA_QUANT: [u8; 64] = [
    17, 18, 24, 47, 99, 99, 99, 99, 18, 21, 26, 66, 99, 99, 99, 99, 24, 26, 56, 99, 99, 99, 99, 99,
    47, 66, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99,
];

struct HuffmanSpec {
    lengths: [u8; 16],
    symbols: &'static [u8],
}

const LUMA_DC: HuffmanSpec = HuffmanSpec {
    lengths: [0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0],
    symbols: &[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11],
};
const CHROMA_DC: HuffmanSpec = HuffmanSpec {
    lengths: [0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0],
    symbols: &[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11],
};
const LUMA_AC: HuffmanSpec = HuffmanSpec {
    lengths: [0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d],
    symbols: &[
        0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61,
        0x07, 0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xa1, 0x08, 0x23, 0x42, 0xb1, 0xc1, 0x15, 0x52,
        0xd1, 0xf0, 0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0a, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x25,
        0x26, 0x27, 0x28, 0x29, 0x2a, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45,
        0x46, 0x47, 0x48, 0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63, 0x64,
        0x65, 0x66, 0x67, 0x68, 0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x83,
        0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99,
        0x9a, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6,
        0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3,
        0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe1, 0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8,
        0xe9, 0xea, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0xfa,
    ],
};
const CHROMA_AC: HuffmanSpec = HuffmanSpec {
    lengths: [0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77],
    symbols: &[
        0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41, 0x51, 0x07, 0x61,
        0x71, 0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xa1, 0xb1, 0xc1, 0x09, 0x23, 0x33,
        0x52, 0xf0, 0x15, 0x62, 0x72, 0xd1, 0x0a, 0x16, 0x24, 0x34, 0xe1, 0x25, 0xf1, 0x17, 0x18,
        0x19, 0x1a, 0x26, 0x27, 0x28, 0x29, 0x2a, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44,
        0x45, 0x46, 0x47, 0x48, 0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63,
        0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a,
        0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97,
        0x98, 0x99, 0x9a, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4,
        0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca,
        0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7,
        0xe8, 0xe9, 0xea, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0xfa,
    ],
};

type Block = [[f32; 8]; 8];

/// Code and length for each symbol.
type Codes = [(u32, u32); 256];

fn huffman_codes(spec: &HuffmanSpec) -> Codes {
    let mut codes = [(0, 0); 256];
    let mut code = 0u32;
    let mut next = spec.symbols.iter();
    for (index, &count) in spec.lengths.iter().enumerate() {
        for &symbol in next.by_ref().take(count as usize) {
            codes[symbol as usize] = (code, index as u32 + 1);
            code += 1;
        }
        code <<= 1;
    }
    codes
}

fn scaled_quant(base: &[u8; 64], quality: u8) -> [u8; 64] {
    let quality = u32::from(quality.clamp(1, 100));
    let scale = if quality < 50 {
        5000 / quality
    } else {
        200 - 2 * quality
    };
    base.map(|value| ((u32::from(value) * scale + 50) / 100).clamp(1, 255) as u8)
}

/// Multipliers that quantize and undo the scaling of [`dct_pass`] in one step.
/// Blocks come out of the transform transposed, so these are transposed too.
fn reciprocals(quant: &[u8; 64]) -> [f32; 64] {
    const SCALE: [f32; 8] = [
        1.0,
        1.387_039_8,
        1.306_563,
        1.175_875_6,
        1.0,
        0.785_694_96,
        0.541_196_1,
        0.275_899_38,
    ];
    let mut out = [0.0; 64];
    for row in 0..8 {
        for col in 0..8 {
            out[col * 8 + row] =
                1.0 / (f32::from(quant[row * 8 + col]) * SCALE[row] * SCALE[col] * 8.0);
        }
    }
    out
}

/// One dimension of the Arai, Agui and Nakajima transform, on eight columns at
/// once. Written over whole rows so the compiler can use vector instructions.
#[inline(always)]
fn dct_pass(b: &mut Block) {
    for i in 0..8 {
        let (s07, d07) = (b[0][i] + b[7][i], b[0][i] - b[7][i]);
        let (s16, d16) = (b[1][i] + b[6][i], b[1][i] - b[6][i]);
        let (s25, d25) = (b[2][i] + b[5][i], b[2][i] - b[5][i]);
        let (s34, d34) = (b[3][i] + b[4][i], b[3][i] - b[4][i]);

        let (e0, e3) = (s07 + s34, s07 - s34);
        let (e1, e2) = (s16 + s25, s16 - s25);
        b[0][i] = e0 + e1;
        b[4][i] = e0 - e1;
        let z = (e2 + e3) * std::f32::consts::FRAC_1_SQRT_2;
        b[2][i] = e3 + z;
        b[6][i] = e3 - z;

        let (o0, o1, o2) = (d34 + d25, d25 + d16, d16 + d07);
        let z5 = (o0 - o2) * 0.382_683_43;
        let z2 = o0 * 0.541_196_1 + z5;
        let z4 = o2 * 1.306_563 + z5;
        let z3 = o1 * std::f32::consts::FRAC_1_SQRT_2;
        let (z11, z13) = (d07 + z3, d07 - z3);
        b[5][i] = z13 + z2;
        b[3][i] = z13 - z2;
        b[1][i] = z11 + z4;
        b[7][i] = z11 - z4;
    }
}

#[inline(always)]
fn transpose(b: &Block) -> Block {
    let mut out = [[0.0; 8]; 8];
    for (row, line) in b.iter().enumerate() {
        for (col, &value) in line.iter().enumerate() {
            out[col][row] = value;
        }
    }
    out
}

struct Component {
    reciprocal: [f32; 64],
    dc: Codes,
    ac: Codes,
}

struct BitWriter {
    out: Vec<u8>,
    bits: u64,
    count: u32,
}

impl BitWriter {
    #[inline(always)]
    fn put(&mut self, code: u32, length: u32) {
        self.bits = (self.bits << length) | u64::from(code);
        self.count += length;
        if self.count >= 32 {
            self.count -= 32;
            let word = (self.bits >> self.count) as u32;
            let bytes = word.to_be_bytes();
            // A 0xFF byte must be followed by zero, or it would read as a marker.
            if bytes.contains(&0xff) {
                for byte in bytes {
                    self.push(byte);
                }
            } else {
                self.out.extend_from_slice(&bytes);
            }
        }
    }

    fn push(&mut self, byte: u8) {
        self.out.push(byte);
        if byte == 0xff {
            self.out.push(0);
        }
    }

    fn finish(mut self) -> Vec<u8> {
        while self.count >= 8 {
            self.count -= 8;
            self.push((self.bits >> self.count) as u8);
        }
        if self.count > 0 {
            let pad = 8 - self.count;
            self.push(((self.bits << pad) as u8) | ((1u8 << pad) - 1));
        }
        self.out
    }

    /// A value's size, then its bits. Negative values are stored minus one.
    #[inline(always)]
    fn put_value(&mut self, codes: &Codes, run: u32, value: i32) {
        let size = 32 - value.unsigned_abs().leading_zeros();
        let bits = (if value < 0 { value - 1 } else { value }) as u32 & ((1 << size) - 1);
        let (code, length) = codes[((run << 4) | size) as usize];
        self.put((code << size) | bits, length + size);
    }

    #[inline(always)]
    fn block(&mut self, samples: &mut Block, component: &Component, previous: &mut i32) {
        dct_pass(samples);
        let mut turned = transpose(samples);
        dct_pass(&mut turned);
        let mut quantized = [0i32; 64];
        for (row, line) in turned.iter().enumerate() {
            for col in 0..8 {
                let scaled = line[col] * component.reciprocal[row * 8 + col];
                // Adding and removing a constant rounds to nearest without a call.
                quantized[row * 8 + col] = (scaled + 16384.5) as i32 - 16384;
            }
        }
        let mut ordered = [0i32; 64];
        let mut used = 0u64;
        for (index, &position) in ZIGZAG.iter().enumerate() {
            // The block is transposed, so rows and columns trade places.
            let value = quantized[((position & 7) << 3 | position >> 3) as usize];
            ordered[index] = value;
            used |= u64::from(value != 0) << index;
        }
        let dc = ordered[0];
        self.put_value(&component.dc, 0, dc - *previous);
        *previous = dc;
        used &= !1;
        let mut last = 0;
        while used != 0 {
            let index = used.trailing_zeros();
            used &= used - 1;
            let mut run = index - last - 1;
            while run > 15 {
                let (code, length) = component.ac[0xf0];
                self.put(code, length);
                run -= 16;
            }
            // Baseline JPEG allows at most ten bits per AC value.
            let value = ordered[index as usize].clamp(-1023, 1023);
            self.put_value(&component.ac, run, value);
            last = index;
        }
        if last != 63 {
            let (code, length) = component.ac[0];
            self.put(code, length);
        }
    }
}

fn segment(out: &mut Vec<u8>, marker: u8, data: &[u8]) {
    out.extend_from_slice(&[0xff, marker]);
    out.extend_from_slice(&(data.len() as u16 + 2).to_be_bytes());
    out.extend_from_slice(data);
}

fn write_headers(out: &mut Vec<u8>, width: u16, height: u16, quants: [&[u8; 64]; 2]) {
    out.extend_from_slice(&[0xff, 0xd8]);
    segment(out, 0xe0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0");
    for (id, quant) in quants.into_iter().enumerate() {
        let mut data = vec![id as u8];
        data.extend(ZIGZAG.iter().map(|&position| quant[position as usize]));
        segment(out, 0xdb, &data);
    }
    let mut frame = vec![8];
    frame.extend_from_slice(&height.to_be_bytes());
    frame.extend_from_slice(&width.to_be_bytes());
    // Three components. Brightness has twice the resolution of the two colours.
    frame.extend_from_slice(&[3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1]);
    segment(out, 0xc0, &frame);
    for (id, spec) in [
        (0x00, &LUMA_DC),
        (0x10, &LUMA_AC),
        (0x01, &CHROMA_DC),
        (0x11, &CHROMA_AC),
    ] {
        let mut data = vec![id];
        data.extend_from_slice(&spec.lengths);
        data.extend_from_slice(spec.symbols);
        segment(out, 0xc4, &data);
    }
    segment(out, 0xda, &[3, 1, 0x00, 2, 0x11, 3, 0x11, 0, 63, 0]);
}

/// Encode GL's bottom-up RGBA rows as an ordinary top-down JPEG. Alpha is ignored.
pub fn encode_bottom_up_rgba_jpeg(
    width: usize,
    height: usize,
    rgba: &[u8],
    quality: u8,
) -> Result<Vec<u8>, String> {
    let (Ok(jpeg_width), Ok(jpeg_height)) = (u16::try_from(width), u16::try_from(height)) else {
        return Err(format!("JPEG dimensions {width}x{height} exceed 65535"));
    };
    if width == 0 || height == 0 || rgba.len() != width * height * 4 {
        return Err(format!(
            "RGBA buffer is {} bytes, which does not match {width}x{height}",
            rgba.len()
        ));
    }
    let luma_quant = scaled_quant(&LUMA_QUANT, quality);
    let chroma_quant = scaled_quant(&CHROMA_QUANT, quality);
    let luma = Component {
        reciprocal: reciprocals(&luma_quant),
        dc: huffman_codes(&LUMA_DC),
        ac: huffman_codes(&LUMA_AC),
    };
    let chroma = Component {
        reciprocal: reciprocals(&chroma_quant),
        dc: huffman_codes(&CHROMA_DC),
        ac: huffman_codes(&CHROMA_AC),
    };
    let mut out = Vec::with_capacity(width * height / 3 + 1024);
    write_headers(
        &mut out,
        jpeg_width,
        jpeg_height,
        [&luma_quant, &chroma_quant],
    );
    let mut writer = BitWriter {
        out,
        bits: 0,
        count: 0,
    };
    let row_bytes = width * 4;
    let mut previous = [0i32; 3];
    for top in (0..height).step_by(16) {
        for left in (0..width).step_by(16) {
            let mut y = [[[0.0f32; 8]; 8]; 4];
            let mut cb = [[0.0f32; 8]; 8];
            let mut cr = [[0.0f32; 8]; 8];
            for row in 0..16 {
                // Past the edge the last row and column repeat.
                let source = height - 1 - (top + row).min(height - 1);
                let line = &rgba[source * row_bytes..(source + 1) * row_bytes];
                let mut pixels = [[0u8; 4]; 16];
                if let Some(full) = line.get(left * 4..left * 4 + 64) {
                    for (pixel, from) in pixels.iter_mut().zip(full.chunks_exact(4)) {
                        pixel.copy_from_slice(from);
                    }
                } else {
                    for (col, pixel) in pixels.iter_mut().enumerate() {
                        let at = (left + col).min(width - 1) * 4;
                        pixel.copy_from_slice(&line[at..at + 4]);
                    }
                }
                let (mut red, mut green, mut blue) = ([0.0f32; 16], [0.0f32; 16], [0.0f32; 16]);
                for col in 0..16 {
                    red[col] = f32::from(pixels[col][0]);
                    green[col] = f32::from(pixels[col][1]);
                    blue[col] = f32::from(pixels[col][2]);
                }
                let half = (row / 8) * 2;
                for col in 0..8 {
                    y[half][row % 8][col] =
                        0.299 * red[col] + 0.587 * green[col] + 0.114 * blue[col] - 128.0;
                }
                for col in 0..8 {
                    y[half + 1][row % 8][col] =
                        0.299 * red[col + 8] + 0.587 * green[col + 8] + 0.114 * blue[col + 8]
                            - 128.0;
                }
                // Each colour sample is the average of four pixels.
                for col in 0..8 {
                    let r = (red[col * 2] + red[col * 2 + 1]) * 0.25;
                    let g = (green[col * 2] + green[col * 2 + 1]) * 0.25;
                    let b = (blue[col * 2] + blue[col * 2 + 1]) * 0.25;
                    cb[row / 2][col] += -0.168_735_9 * r - 0.331_264_1 * g + 0.5 * b;
                    cr[row / 2][col] += 0.5 * r - 0.418_687_6 * g - 0.081_312_41 * b;
                }
            }
            for block in &mut y {
                writer.block(block, &luma, &mut previous[0]);
            }
            writer.block(&mut cb, &chroma, &mut previous[1]);
            writer.block(&mut cr, &chroma, &mut previous[2]);
        }
    }
    let mut out = writer.finish();
    out.extend_from_slice(&[0xff, 0xd9]);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn picture(width: usize, height: usize) -> Vec<u8> {
        let mut pixels = Vec::new();
        for y in 0..height {
            for x in 0..width {
                pixels.extend_from_slice(&[
                    (x * 255 / width) as u8,
                    (y * 255 / height) as u8,
                    if (x / 8 + y / 8) % 2 == 0 { 220 } else { 30 },
                    255,
                ]);
            }
        }
        pixels
    }

    #[test]
    fn writes_one_complete_image_for_any_size() {
        for (width, height) in [(1, 1), (16, 16), (17, 9), (64, 64), (250, 131)] {
            let jpeg =
                encode_bottom_up_rgba_jpeg(width, height, &picture(width, height), 82).unwrap();
            assert!(jpeg.starts_with(&[0xff, 0xd8, 0xff, 0xe0]));
            assert!(jpeg.ends_with(&[0xff, 0xd9]));
            let frame = jpeg.windows(2).position(|w| w == [0xff, 0xc0]).unwrap();
            assert_eq!(jpeg[frame + 5..frame + 7], (height as u16).to_be_bytes());
            assert_eq!(jpeg[frame + 7..frame + 9], (width as u16).to_be_bytes());
            // No marker may appear inside the picture data.
            let scan = jpeg.windows(2).position(|w| w == [0xff, 0xda]).unwrap() + 14;
            assert!(jpeg[scan..jpeg.len() - 2]
                .windows(2)
                .all(|w| w[0] != 0xff || w[1] == 0));
        }
    }

    #[test]
    fn huffman_tables_are_complete() {
        for spec in [&LUMA_DC, &CHROMA_DC, &LUMA_AC, &CHROMA_AC] {
            let total: usize = spec.lengths.iter().map(|&n| usize::from(n)).sum();
            assert_eq!(total, spec.symbols.len());
        }
    }

    #[test]
    fn transform_matches_the_definition() {
        let mut samples = [[0.0f32; 8]; 8];
        for (row, line) in samples.iter_mut().enumerate() {
            for (col, value) in line.iter_mut().enumerate() {
                *value = ((row * 37 + col * 91 + row * col * 13) % 256) as f32 - 128.0;
            }
        }
        let original = samples;
        dct_pass(&mut samples);
        let mut turned = transpose(&samples);
        dct_pass(&mut turned);
        let unscale = reciprocals(&[1; 64]);
        for v in 0..8 {
            for u in 0..8 {
                let mut sum = 0.0f64;
                for (y, line) in original.iter().enumerate() {
                    for (x, &value) in line.iter().enumerate() {
                        let angle = |at: usize, k: usize| {
                            ((2 * at + 1) as f64 * k as f64 * std::f64::consts::PI / 16.0).cos()
                        };
                        sum += f64::from(value) * angle(x, u) * angle(y, v);
                    }
                }
                let norm = |k: usize| if k == 0 { 0.5f64.sqrt() } else { 1.0 };
                let expected = sum * norm(u) * norm(v) / 4.0;
                let got = f64::from(turned[u][v] * unscale[u * 8 + v]);
                assert!((got - expected).abs() < 0.01, "{u},{v}: {got} {expected}");
            }
        }
    }

    #[test]
    fn rejects_buffers_that_do_not_match() {
        assert!(encode_bottom_up_rgba_jpeg(4, 4, &[0; 63], 82).is_err());
        assert!(encode_bottom_up_rgba_jpeg(0, 4, &[], 82).is_err());
        assert!(encode_bottom_up_rgba_jpeg(65536, 1, &[0; 65536 * 4], 82).is_err());
    }

    /// Writes a picture for checking with an independent decoder.
    #[test]
    #[ignore]
    fn bench_preview_jpeg() {
        let pixels = picture(1280, 720);
        let mut times = Vec::new();
        let mut jpeg = Vec::new();
        for _ in 0..40 {
            let start = std::time::Instant::now();
            jpeg = encode_bottom_up_rgba_jpeg(1280, 720, &pixels, LIVE_QUALITY).unwrap();
            times.push(start.elapsed());
        }
        times.sort();
        println!(
            "JPEG bytes {} median {:?} p95 {:?}",
            jpeg.len(),
            times[20],
            times[38]
        );
        if let Ok(path) = std::env::var("TONIC_JPEG_OUT") {
            std::fs::write(path, jpeg).unwrap();
        }
    }
}
