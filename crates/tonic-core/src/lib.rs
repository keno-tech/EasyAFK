#![forbid(unsafe_code)]

//! Pure-safe control-plane primitives for Tonic, adapted from Cordial's
//! deeplink, cookie and FastFlag modules (GPL-3.0-or-later) plus supervisor
//! IPC framing.

pub mod cookies;
pub mod deeplink;
pub mod device_profile;
pub mod fflags;
pub mod ipc;
pub mod jpeg;
pub mod png;
pub mod profile;
pub mod socket;
