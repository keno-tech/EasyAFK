use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use std::io::{Read, Write};
use thiserror::Error;

/// Maximum length-prefixed control socket frame size (64 KiB).
pub const MAX_FRAME_LEN: usize = 64 * 1024;
/// Highest Linux evdev key code accepted by [`ControlRequest::SendKey`]
/// (`KEY_MAX`, `0x2ff`).
pub const MAX_EVDEV_CODE: i32 = 0x2ff;
/// Maximum UTF-8 byte length accepted by [`ControlRequest::SendText`].
pub const MAX_SEND_TEXT_BYTES: usize = 4096;
/// Maximum byte length of a server-selecting launch code (`job_id`,
/// `access_code`, `link_code`).
pub const MAX_LAUNCH_FIELD_BYTES: usize = 256;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum GraphicsMode {
    Minimal,
    CpuRender,
}

/// Mouse action for [`ControlRequest::SendMouse`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum MouseAction {
    Move,
    #[serde(alias = "button_down")]
    ButtonDown,
    #[serde(alias = "button_up")]
    ButtonUp,
    Wheel,
}

impl MouseAction {
    pub fn parse(text: &str) -> Option<Self> {
        match text.trim().to_ascii_lowercase().as_str() {
            "move" => Some(Self::Move),
            "button-down" | "button_down" => Some(Self::ButtonDown),
            "button-up" | "button_up" => Some(Self::ButtonUp),
            "wheel" => Some(Self::Wheel),
            _ => None,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Move => "move",
            Self::ButtonDown => "button-down",
            Self::ButtonUp => "button-up",
            Self::Wheel => "wheel",
        }
    }
}

/// Validate a non-secret server-selecting launch field. Errors name the field
/// and the rule, never the value (codes are credentials).
pub fn validate_launch_field(field: &str, value: &str) -> Result<(), String> {
    if value.is_empty() {
        return Err(format!("{field} must not be empty"));
    }
    if value.len() > MAX_LAUNCH_FIELD_BYTES {
        return Err(format!(
            "{field} is {} bytes; the limit is {MAX_LAUNCH_FIELD_BYTES}",
            value.len()
        ));
    }
    if value.chars().any(|c| c.is_control()) {
        return Err(format!("{field} must not contain control characters"));
    }
    Ok(())
}

/// Bounds-check a [`ControlRequest::SendKey`] payload.
pub fn validate_send_key(evdev_code: i32, modifiers: i32) -> Result<(), String> {
    if !(1..=MAX_EVDEV_CODE).contains(&evdev_code) {
        return Err(format!(
            "evdev_code {evdev_code} is out of range 1..={MAX_EVDEV_CODE}"
        ));
    }
    if modifiers < 0 {
        return Err("modifiers must be non-negative".into());
    }
    Ok(())
}

/// Check finite coordinates and button bounds for a [`ControlRequest::SendMouse`]
/// payload.
pub fn validate_send_mouse(
    action: MouseAction,
    x: f32,
    y: f32,
    dx: f32,
    dy: f32,
    button: i32,
    wheel: f32,
) -> Result<(), String> {
    for (name, value) in [("x", x), ("y", y), ("dx", dx), ("dy", dy), ("wheel", wheel)] {
        if !value.is_finite() {
            return Err(format!("{name} must be finite"));
        }
    }
    if !(0..=0x1f).contains(&button) {
        return Err(format!("button {button} is out of range 0..=31"));
    }
    if matches!(action, MouseAction::ButtonDown | MouseAction::ButtonUp) && button == 0 {
        return Err("button must be non-zero for button-down/button-up".into());
    }
    Ok(())
}

/// Check bounds and NUL exclusion for a [`ControlRequest::SendText`] payload.
/// The error reports only the size, never the text.
pub fn validate_send_text(text: &str) -> Result<(), String> {
    if text.len() > MAX_SEND_TEXT_BYTES {
        return Err(format!(
            "text is {} bytes; the limit is {MAX_SEND_TEXT_BYTES}",
            text.len()
        ));
    }
    if text.contains('\0') {
        return Err("text must not contain NUL".into());
    }
    Ok(())
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum ControlRequest {
    Status,
    Launch {
        place_id: u64,
        #[serde(default)]
        job_id: Option<String>,
        #[serde(default)]
        access_code: Option<String>,
        #[serde(default)]
        link_code: Option<String>,
    },
    Leave,
    SetMode {
        mode: GraphicsMode,
    },
    /// Apply both settings on the rendering adapter in one update.
    SetTuning {
        mode: GraphicsMode,
        fps: u16,
    },
    Screenshot,
    /// The next frame as JPEG, for a live view. Several can wait at once.
    /// Answered with [`ControlResponse::Frame`].
    Frame,
    SendKey {
        evdev_code: i32,
        down: bool,
        #[serde(default)]
        modifiers: i32,
    },
    SendMouse {
        action: MouseAction,
        x: f32,
        y: f32,
        #[serde(default)]
        dx: f32,
        #[serde(default)]
        dy: f32,
        #[serde(default)]
        button: i32,
        #[serde(default)]
        wheel: f32,
    },
    SendText {
        text: String,
        #[serde(default)]
        submit: bool,
    },
    Shutdown,
}

/// The text box being edited in the game, in viewport pixels. Roblox leaves
/// drawing its text to the phone's own keyboard field, so whoever shows the
/// frame has to draw it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TextBox {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
    pub font_size: i32,
    /// Roblox's `TextXAlignment`: left 0, right 1, center 2.
    pub align: i32,
    pub multiline: bool,
    /// Packed ARGB.
    pub color: u32,
    /// Dots for a password.
    pub text: String,
    /// In UTF-16 units, like a browser counts.
    pub caret: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum ControlResponse {
    /// Acknowledgement for a command. Kept unchanged for backward
    /// compatibility with existing `{status:"ok", mode, pid}` peers.
    Ok {
        mode: GraphicsMode,
        pid: u32,
    },
    /// Structured answer to [`ControlRequest::Status`]: process identity,
    /// resolved runtime tuning, game activity, uptime and Linux RSS.
    Status {
        pid: u32,
        mode: GraphicsMode,
        fps: u16,
        state: String,
        #[serde(default)]
        place_id: Option<u64>,
        uptime_ms: u64,
        #[serde(default)]
        rss_kib: Option<u64>,
        #[serde(default)]
        peak_rss_kib: Option<u64>,
    },
    /// Answer to [`ControlRequest::Screenshot`]: owner-only PNG written under
    /// `<profile>/screenshots/`. The image itself stays on disk; only its
    /// path, dimensions and byte count cross the control socket.
    Screenshot {
        path: String,
        width: u32,
        height: u32,
        bytes: u64,
    },
    /// Answer to [`ControlRequest::Frame`]: an owner-only JPEG in the same
    /// place, and the text box being edited, if any.
    Frame {
        path: String,
        bytes: u64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        text_box: Option<TextBox>,
    },
    Error {
        message: String,
    },
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum IpcError {
    #[error("frame length {0} exceeds {MAX_FRAME_LEN} bytes")]
    FrameTooLarge(usize),
    #[error("invalid JSON payload: {0}")]
    InvalidPayload(String),
    #[error("frame I/O error: {0}")]
    Io(String),
}

/// Encodes a serializable message as `[u32 big-endian length][JSON bytes]`.
pub fn encode_frame<T: Serialize>(msg: &T) -> Result<Vec<u8>, IpcError> {
    let json = serde_json::to_vec(msg).map_err(|e| IpcError::InvalidPayload(e.to_string()))?;
    if json.len() > MAX_FRAME_LEN {
        return Err(IpcError::FrameTooLarge(json.len()));
    }
    let len = json.len() as u32;
    let mut out = Vec::with_capacity(4 + json.len());
    out.extend_from_slice(&len.to_be_bytes());
    out.extend_from_slice(&json);
    Ok(out)
}

/// Attempts to decode one `[u32 big-endian length][JSON bytes]` frame from `buf`.
/// Returns `Ok(None)` when `buf` does not yet contain a complete frame.
pub fn decode_frame<T: for<'de> Deserialize<'de>>(
    buf: &[u8],
) -> Result<Option<(T, usize)>, IpcError> {
    if buf.len() < 4 {
        return Ok(None);
    }
    let len = u32::from_be_bytes([buf[0], buf[1], buf[2], buf[3]]) as usize;
    if len > MAX_FRAME_LEN {
        return Err(IpcError::FrameTooLarge(len));
    }
    let total = 4 + len;
    if buf.len() < total {
        return Ok(None);
    }
    let msg = serde_json::from_slice(&buf[4..total])
        .map_err(|e| IpcError::InvalidPayload(e.to_string()))?;
    Ok(Some((msg, total)))
}

/// Reads one length-prefixed frame from `reader`.
///
/// Returns `Ok(None)` on a clean EOF before any header byte. An oversized
/// length header is rejected before allocating or reading the payload. A
/// truncated header or payload is an error, and malformed JSON is surfaced as
/// [`IpcError::InvalidPayload`].
pub fn read_frame<R: Read, T: DeserializeOwned>(reader: &mut R) -> Result<Option<T>, IpcError> {
    let mut header = [0u8; 4];
    let mut filled = 0;
    while filled < header.len() {
        match reader.read(&mut header[filled..]) {
            Ok(0) if filled == 0 => return Ok(None),
            Ok(0) => return Err(IpcError::InvalidPayload("truncated frame header".into())),
            Ok(n) => filled += n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(IpcError::Io(e.to_string())),
        }
    }
    let len = u32::from_be_bytes(header) as usize;
    if len > MAX_FRAME_LEN {
        return Err(IpcError::FrameTooLarge(len));
    }
    let mut payload = vec![0u8; len];
    reader.read_exact(&mut payload).map_err(|e| {
        if e.kind() == std::io::ErrorKind::UnexpectedEof {
            IpcError::InvalidPayload("truncated frame payload".into())
        } else {
            IpcError::Io(e.to_string())
        }
    })?;
    let msg =
        serde_json::from_slice(&payload).map_err(|e| IpcError::InvalidPayload(e.to_string()))?;
    Ok(Some(msg))
}

/// Writes one length-prefixed frame and flushes it.
pub fn write_frame<W: Write, T: Serialize>(writer: &mut W, msg: &T) -> Result<(), IpcError> {
    let frame = encode_frame(msg)?;
    writer
        .write_all(&frame)
        .map_err(|e| IpcError::Io(e.to_string()))?;
    writer.flush().map_err(|e| IpcError::Io(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn roundtrips_control_frame() {
        let req = ControlRequest::Launch {
            place_id: 1818,
            job_id: Some("srv-1".to_string()),
            access_code: Some("access-secret".to_string()),
            link_code: Some("link-secret".to_string()),
        };
        let bytes = encode_frame(&req).unwrap();
        assert_eq!(decode_frame::<ControlRequest>(&bytes[..2]).unwrap(), None);
        let (decoded, consumed) = decode_frame::<ControlRequest>(&bytes).unwrap().unwrap();
        assert_eq!(decoded, req);
        assert_eq!(consumed, bytes.len());
    }

    #[test]
    fn legacy_launch_frame_decodes_without_server_codes() {
        let legacy = br#"{"op":"launch","place_id":1818,"job_id":"srv-1"}"#;
        let req: ControlRequest = serde_json::from_slice(legacy).unwrap();
        assert_eq!(
            req,
            ControlRequest::Launch {
                place_id: 1818,
                job_id: Some("srv-1".into()),
                access_code: None,
                link_code: None,
            }
        );
        let legacy_no_job = br#"{"op":"launch","place_id":1818}"#;
        assert_eq!(
            serde_json::from_slice::<ControlRequest>(legacy_no_job).unwrap(),
            ControlRequest::Launch {
                place_id: 1818,
                job_id: None,
                access_code: None,
                link_code: None,
            }
        );
    }

    #[test]
    fn roundtrips_headless_input_requests_and_mouse_actions() {
        let requests = [
            ControlRequest::SendKey {
                evdev_code: 30,
                down: true,
                modifiers: 0,
            },
            ControlRequest::SendKey {
                evdev_code: 30,
                down: false,
                modifiers: 1,
            },
            ControlRequest::SendMouse {
                action: MouseAction::Move,
                x: 10.5,
                y: 20.25,
                dx: -1.5,
                dy: 2.0,
                button: 0,
                wheel: 0.0,
            },
            ControlRequest::SendMouse {
                action: MouseAction::ButtonDown,
                x: 10.0,
                y: 20.0,
                dx: 0.0,
                dy: 0.0,
                button: 1,
                wheel: 0.0,
            },
            ControlRequest::SendMouse {
                action: MouseAction::ButtonUp,
                x: 10.0,
                y: 20.0,
                dx: 0.0,
                dy: 0.0,
                button: 2,
                wheel: 0.0,
            },
            ControlRequest::SendMouse {
                action: MouseAction::Wheel,
                x: 10.0,
                y: 20.0,
                dx: 0.0,
                dy: 0.0,
                button: 0,
                wheel: -1.0,
            },
            ControlRequest::SendText {
                text: "héllo".into(),
                submit: true,
            },
        ];
        for req in requests {
            let bytes = encode_frame(&req).unwrap();
            let (decoded, consumed) = decode_frame::<ControlRequest>(&bytes).unwrap().unwrap();
            assert_eq!(decoded, req);
            assert_eq!(consumed, bytes.len());
        }
        let key: ControlRequest =
            serde_json::from_str(r#"{"op":"send_key","evdev_code":30,"down":true}"#).unwrap();
        assert_eq!(
            key,
            ControlRequest::SendKey {
                evdev_code: 30,
                down: true,
                modifiers: 0,
            }
        );
        let mouse: ControlRequest =
            serde_json::from_str(r#"{"op":"send_mouse","action":"wheel","x":1,"y":2}"#).unwrap();
        assert_eq!(
            mouse,
            ControlRequest::SendMouse {
                action: MouseAction::Wheel,
                x: 1.0,
                y: 2.0,
                dx: 0.0,
                dy: 0.0,
                button: 0,
                wheel: 0.0,
            }
        );
        let text: ControlRequest =
            serde_json::from_str(r#"{"op":"send_text","text":"hi"}"#).unwrap();
        assert_eq!(
            text,
            ControlRequest::SendText {
                text: "hi".into(),
                submit: false,
            }
        );
        for (action, label) in [
            (MouseAction::Move, "move"),
            (MouseAction::ButtonDown, "button-down"),
            (MouseAction::ButtonUp, "button-up"),
            (MouseAction::Wheel, "wheel"),
        ] {
            assert_eq!(MouseAction::parse(label), Some(action));
            assert_eq!(action.label(), label);
        }
    }

    #[test]
    fn input_and_launch_bounds_reject_bad_values_without_echoing_secrets() {
        for (code, modifiers) in [(0, 0), (-1, 0), (MAX_EVDEV_CODE + 1, 0), (30, -1)] {
            assert!(
                validate_send_key(code, modifiers).is_err(),
                "code={code} modifiers={modifiers}"
            );
        }
        assert!(validate_send_key(1, 0).is_ok());
        assert!(validate_send_key(MAX_EVDEV_CODE, 0).is_ok());

        for bad in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
            assert!(validate_send_mouse(MouseAction::Move, bad, 0.0, 0.0, 0.0, 0, 0.0).is_err());
            assert!(validate_send_mouse(MouseAction::Move, 0.0, bad, 0.0, 0.0, 0, 0.0).is_err());
            assert!(validate_send_mouse(MouseAction::Move, 0.0, 0.0, bad, 0.0, 0, 0.0).is_err());
            assert!(validate_send_mouse(MouseAction::Move, 0.0, 0.0, 0.0, bad, 0, 0.0).is_err());
            assert!(validate_send_mouse(MouseAction::Wheel, 0.0, 0.0, 0.0, 0.0, 0, bad).is_err());
        }
        assert!(validate_send_mouse(MouseAction::ButtonDown, 1.0, 2.0, 0.0, 0.0, 0, 0.0).is_err());
        assert!(validate_send_mouse(MouseAction::ButtonUp, 1.0, 2.0, 0.0, 0.0, 0, 0.0).is_err());
        assert!(validate_send_mouse(MouseAction::ButtonUp, 1.0, 2.0, 0.0, 0.0, 32, 0.0).is_err());
        assert!(validate_send_mouse(MouseAction::Move, 1.0, 2.0, 3.0, 4.0, 0, 0.0).is_ok());
        assert!(validate_send_mouse(MouseAction::ButtonDown, 1.0, 2.0, 0.0, 0.0, 1, 0.0).is_ok());
        assert!(validate_send_mouse(MouseAction::ButtonUp, 1.0, 2.0, 0.0, 0.0, 2, 0.0).is_ok());
        assert!(validate_send_mouse(MouseAction::Wheel, 1.0, 2.0, 0.0, 0.0, 0, 1.0).is_ok());

        let ok_text = "é".repeat(MAX_SEND_TEXT_BYTES / 2);
        assert_eq!(ok_text.len(), MAX_SEND_TEXT_BYTES);
        assert!(validate_send_text(&ok_text).is_ok());
        assert!(validate_send_text(&format!("{ok_text}x")).is_err());
        assert!(validate_send_text("bad\0text").is_err());
        assert!(validate_send_text("").is_ok());

        assert!(validate_launch_field("access_code", "abc123").is_ok());
        assert!(validate_launch_field("access_code", "").is_err());
        assert!(validate_launch_field("link_code", "a\nb").is_err());
        assert!(validate_launch_field("job_id", &"x".repeat(MAX_LAUNCH_FIELD_BYTES + 1)).is_err());
        let err = validate_launch_field("access_code", "secret\nvalue").unwrap_err();
        assert!(!err.contains("secret"), "{err}");
    }

    #[test]
    fn rejects_oversized_frame_header() {
        let header = ((MAX_FRAME_LEN as u32) + 1).to_be_bytes();
        assert_eq!(
            decode_frame::<ControlRequest>(&header),
            Err(IpcError::FrameTooLarge(MAX_FRAME_LEN + 1))
        );
    }

    #[test]
    fn a_status_response_roundtrips_structurally() {
        let resp = ControlResponse::Status {
            pid: 4321,
            mode: GraphicsMode::CpuRender,
            fps: 12,
            state: "in_game".into(),
            place_id: Some(1818),
            uptime_ms: 1500,
            rss_kib: Some(1024),
            peak_rss_kib: Some(2048),
        };
        let bytes = encode_frame(&resp).unwrap();
        let (decoded, consumed) = decode_frame::<ControlResponse>(&bytes).unwrap().unwrap();
        assert_eq!(decoded, resp);
        assert_eq!(consumed, bytes.len());
        let json = serde_json::to_value(&resp).unwrap();
        assert_eq!(json["status"], "status");
        assert_eq!(json["mode"], "cpu-render");
        assert_eq!(json["pid"], 4321);
        assert_eq!(json["fps"], 12);
        assert_eq!(json["state"], "in_game");
        assert_eq!(json["place_id"], 1818);
        assert_eq!(json["uptime_ms"], 1500);
        assert_eq!(json["rss_kib"], 1024);
        assert_eq!(json["peak_rss_kib"], 2048);
    }

    #[test]
    fn a_screenshot_response_roundtrips_structurally() {
        let resp = ControlResponse::Screenshot {
            path: "/tmp/profile/screenshots/screenshot-1.png".into(),
            width: 1280,
            height: 720,
            bytes: 12345,
        };
        let bytes = encode_frame(&resp).unwrap();
        let (decoded, consumed) = decode_frame::<ControlResponse>(&bytes).unwrap().unwrap();
        assert_eq!(decoded, resp);
        assert_eq!(consumed, bytes.len());
        let json = serde_json::to_value(&resp).unwrap();
        assert_eq!(json["status"], "screenshot");
        assert_eq!(json["path"], "/tmp/profile/screenshots/screenshot-1.png");
        assert_eq!(json["width"], 1280);
        assert_eq!(json["height"], 720);
        assert_eq!(json["bytes"], 12345);
    }

    #[test]
    fn legacy_ok_response_still_decodes() {
        let legacy = br#"{"status":"ok","mode":"minimal","pid":42}"#;
        let resp: ControlResponse = serde_json::from_slice(legacy).unwrap();
        assert_eq!(
            resp,
            ControlResponse::Ok {
                mode: GraphicsMode::Minimal,
                pid: 42
            }
        );
        let encoded = serde_json::to_string(&resp).unwrap();
        assert_eq!(
            serde_json::from_str::<ControlResponse>(&encoded).unwrap(),
            resp
        );
    }

    #[test]
    fn read_frame_decodes_successive_frames_and_clean_eof() {
        let first = ControlRequest::Status;
        let second = ControlRequest::Shutdown;
        let mut bytes = encode_frame(&first).unwrap();
        bytes.extend_from_slice(&encode_frame(&second).unwrap());
        let mut cursor = Cursor::new(bytes);
        assert_eq!(
            read_frame::<_, ControlRequest>(&mut cursor).unwrap(),
            Some(first)
        );
        assert_eq!(
            read_frame::<_, ControlRequest>(&mut cursor).unwrap(),
            Some(second)
        );
        assert_eq!(read_frame::<_, ControlRequest>(&mut cursor).unwrap(), None);
    }

    #[test]
    fn read_frame_rejects_truncated_malformed_and_oversized_frames() {
        let truncated_header = [0u8, 0, 0];
        assert!(matches!(
            read_frame::<_, ControlRequest>(&mut Cursor::new(truncated_header)),
            Err(IpcError::InvalidPayload(_))
        ));

        let mut truncated_payload = 8u32.to_be_bytes().to_vec();
        truncated_payload.extend_from_slice(b"{}");
        assert!(matches!(
            read_frame::<_, ControlRequest>(&mut Cursor::new(truncated_payload)),
            Err(IpcError::InvalidPayload(_))
        ));

        let mut malformed = 3u32.to_be_bytes().to_vec();
        malformed.extend_from_slice(b"not");
        assert!(matches!(
            read_frame::<_, ControlRequest>(&mut Cursor::new(malformed)),
            Err(IpcError::InvalidPayload(_))
        ));

        // The oversized header is rejected from the four header bytes alone;
        // the cursor has no payload to read.
        let oversized = ((MAX_FRAME_LEN as u32) + 1).to_be_bytes();
        assert_eq!(
            read_frame::<_, ControlRequest>(&mut Cursor::new(oversized)),
            Err(IpcError::FrameTooLarge(MAX_FRAME_LEN + 1))
        );
    }

    #[test]
    fn write_frame_roundtrips_through_read_frame() {
        let msg = ControlResponse::Error {
            message: "no".into(),
        };
        let mut out = Vec::new();
        write_frame(&mut out, &msg).unwrap();
        assert_eq!(
            read_frame::<_, ControlResponse>(&mut Cursor::new(out)).unwrap(),
            Some(msg)
        );
    }
}
