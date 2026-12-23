//! `ALooper_*` — the per-thread event loop the engine polls.
//!
//! Adapted from Cordial's `crates/cordial-runtime/src/android/looper.rs`
//! (GPL-3.0-or-later). The epoll/eventfd implementation and registration
//! semantics are kept; Cordial's desktop-only pump actions, devctl, clipboard,
//! Wayland/X11 hooks are stripped out. The headless pump still drives
//! GameActivity focus transitions for a live handle and runs the engine-side
//! housekeeping (cookie flush, game log, deeplink and Game.launch ticks) on
//! this thread.

use std::cell::RefCell;
use std::ffi::{c_int, c_void};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Mutex, OnceLock};

/// How many times the engine has polled.
pub static POLLS: AtomicU64 = AtomicU64::new(0);

/// Set when Tonic asked the engine to join a place, for diagnostics.
pub static JOIN_REQUESTED: AtomicBool = AtomicBool::new(false);

pub fn note_join_requested() {
    JOIN_REQUESTED.store(true, Ordering::Relaxed);
}

/// How long an "infinite" `ALooper_pollOnce` is allowed to sleep. A bounded
/// ceiling converts a lost wakeup into one late frame instead of a dead loop.
const BLOCK_CEILING_MS: c_int = 50;

/// Infinite waits that hit `BLOCK_CEILING_MS` with no event to report.
pub static BLOCK_EXPIRED: AtomicU64 = AtomicU64::new(0);

/// Who is polling, with what timeout, and what `epoll_wait` hands back.
mod census {
    use super::{c_int, AtomicU64, Ordering};
    use std::sync::OnceLock;

    const SLOTS: usize = 24;

    #[repr(align(64))]
    pub struct Slot {
        pub tid: AtomicU64,
        pub calls: AtomicU64,
        pub t_block: AtomicU64,
        pub t_zero: AtomicU64,
        pub t_short: AtomicU64,
        pub t_long: AtomicU64,
        pub r_empty: AtomicU64,
        pub r_wake: AtomicU64,
        pub r_callback: AtomicU64,
        pub r_ident: AtomicU64,
        pub r_unclaimed: AtomicU64,
        pub last_unclaimed_fd: AtomicU64,
    }

    impl Slot {
        const fn new() -> Slot {
            #[allow(clippy::declare_interior_mutable_const)]
            const Z: AtomicU64 = AtomicU64::new(0);
            Slot {
                tid: Z,
                calls: Z,
                t_block: Z,
                t_zero: Z,
                t_short: Z,
                t_long: Z,
                r_empty: Z,
                r_wake: Z,
                r_callback: Z,
                r_ident: Z,
                r_unclaimed: Z,
                last_unclaimed_fd: Z,
            }
        }
    }

    #[allow(clippy::declare_interior_mutable_const)]
    const FREE: Slot = Slot::new();
    pub static SLOTS_TABLE: [Slot; SLOTS] = [FREE; SLOTS];
    pub static OVERFLOW: AtomicU64 = AtomicU64::new(0);

    #[inline(always)]
    pub fn bump(c: &AtomicU64) {
        c.store(c.load(Ordering::Relaxed).wrapping_add(1), Ordering::Relaxed);
    }

    extern "C" {
        fn gettid() -> c_int;
    }

    thread_local! {
        static MINE: std::cell::Cell<usize> = const { std::cell::Cell::new(usize::MAX) };
    }

    pub fn slot() -> Option<&'static Slot> {
        let idx = MINE.with(|m| {
            let cached = m.get();
            if cached != usize::MAX {
                return cached;
            }
            // SAFETY: `gettid` takes no arguments and returns the caller's
            // kernel thread id.
            let tid = unsafe { gettid() } as u64;
            for (i, s) in SLOTS_TABLE.iter().enumerate() {
                if s.tid
                    .compare_exchange(0, tid, Ordering::AcqRel, Ordering::Relaxed)
                    .is_ok()
                {
                    m.set(i);
                    return i;
                }
            }
            m.set(SLOTS);
            SLOTS
        });
        SLOTS_TABLE.get(idx)
    }

    pub fn on() -> bool {
        static ON: OnceLock<bool> = OnceLock::new();
        *ON.get_or_init(|| std::env::var_os("TONIC_INSTR").is_some())
    }
}

// Return values from android/looper.h.
pub const POLL_WAKE: c_int = -1;
pub const POLL_CALLBACK: c_int = -2;
pub const POLL_TIMEOUT: c_int = -3;
pub const POLL_ERROR: c_int = -4;

/// Zero-timeout polls answered with a short sleep once the loop is visibly
/// idle, capping a busy-spin engine at a few thousand iterations a second.
const ZERO_TIMEOUT_COALESCE_US_DEFAULT: u64 = 250;
const IDLE_SPIN_THRESHOLD: u64 = 64;

#[repr(C)]
struct Timespec {
    tv_sec: i64,
    tv_nsec: i64,
}

extern "C" {
    fn nanosleep(req: *const Timespec, rem: *mut Timespec) -> c_int;
}

fn zero_timeout_coalesce_ns() -> u64 {
    static NS: OnceLock<u64> = OnceLock::new();
    *NS.get_or_init(|| {
        std::env::var("TONIC_POLL_COALESCE_US")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(ZERO_TIMEOUT_COALESCE_US_DEFAULT)
            * 1_000
    })
}

/// Zero-timeout polls answered from the idle damper rather than the kernel.
pub static POLLS_COALESCED: AtomicU64 = AtomicU64::new(0);

const EVENT_INPUT: c_int = 1 << 0;
const EVENT_OUTPUT: c_int = 1 << 1;
const EVENT_ERROR: c_int = 1 << 2;
const EVENT_HANGUP: c_int = 1 << 3;

const EPOLLIN: u32 = 0x001;
const EPOLLOUT: u32 = 0x004;
const EPOLLERR: u32 = 0x008;
const EPOLLHUP: u32 = 0x010;
const EPOLL_CTL_ADD: c_int = 1;
const EPOLL_CTL_DEL: c_int = 2;

#[cfg_attr(target_arch = "x86_64", repr(C, packed))]
#[cfg_attr(not(target_arch = "x86_64"), repr(C))]
#[derive(Clone, Copy)]
struct EpollEvent {
    events: u32,
    data: u64,
}

extern "C" {
    fn epoll_create1(flags: c_int) -> c_int;
    fn epoll_ctl(epfd: c_int, op: c_int, fd: c_int, event: *mut EpollEvent) -> c_int;
    fn epoll_wait(epfd: c_int, events: *mut EpollEvent, maxevents: c_int, timeout: c_int) -> c_int;
    fn eventfd(initval: u32, flags: c_int) -> c_int;
    fn read(fd: c_int, buf: *mut c_void, count: usize) -> isize;
    fn write(fd: c_int, buf: *const c_void, count: usize) -> isize;
}

struct Registration {
    fd: c_int,
    ident: c_int,
    callback: Option<extern "C" fn(c_int, c_int, *mut c_void) -> c_int>,
    data: *mut c_void,
}

pub struct LooperStats {
    pub tid: i64,
    pub registered: AtomicUsize,
    pub registered_detail: Mutex<String>,
    pub polls: AtomicU64,
    pub events: AtomicU64,
    pub wakes: AtomicU64,
    pub last_event_ms: AtomicU64,
    pub last_wake_ms: AtomicU64,
}

pub static LOOPERS: Mutex<Vec<&'static LooperStats>> = Mutex::new(Vec::new());

pub fn clock_ms() -> u64 {
    static START: OnceLock<std::time::Instant> = OnceLock::new();
    START
        .get_or_init(std::time::Instant::now)
        .elapsed()
        .as_millis() as u64
}

pub struct Looper {
    stats: &'static LooperStats,
    epoll: c_int,
    wake: c_int,
    registrations: RefCell<Vec<Registration>>,
    refs: AtomicUsize,
    empty_zero_streak: AtomicU64,
}

thread_local! {
    static LOOPER: RefCell<Option<&'static Looper>> = const { RefCell::new(None) };
}

impl Looper {
    fn new() -> Option<&'static Looper> {
        // SAFETY: plain syscall wrappers with no pointer arguments.
        let (epoll, wake) = unsafe { (epoll_create1(0), eventfd(0, 0)) };
        if epoll < 0 || wake < 0 {
            return None;
        }
        // SAFETY: `gettid` takes no arguments and cannot fail.
        let tid = unsafe {
            extern "C" {
                fn gettid() -> c_int;
            }
            gettid()
        } as i64;
        let stats: &'static LooperStats = Box::leak(Box::new(LooperStats {
            tid,
            registered: AtomicUsize::new(0),
            registered_detail: Mutex::new(String::new()),
            polls: AtomicU64::new(0),
            events: AtomicU64::new(0),
            wakes: AtomicU64::new(0),
            last_event_ms: AtomicU64::new(clock_ms()),
            last_wake_ms: AtomicU64::new(0),
        }));
        LOOPERS
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push(stats);
        let looper = Box::leak(Box::new(Looper {
            stats,
            epoll,
            wake,
            registrations: RefCell::new(Vec::new()),
            refs: AtomicUsize::new(1),
            empty_zero_streak: AtomicU64::new(0),
        }));

        let mut ev = EpollEvent {
            events: EPOLLIN,
            data: looper.wake as u64,
        };
        // SAFETY: `epoll` and `wake` are open descriptors; `ev` is live.
        unsafe { epoll_ctl(looper.epoll, EPOLL_CTL_ADD, looper.wake, &mut ev) };
        Some(looper)
    }

    fn for_thread() -> Option<&'static Looper> {
        LOOPER.with(|l| *l.borrow())
    }

    fn prepare() -> Option<&'static Looper> {
        LOOPER.with(|slot| {
            let mut slot = slot.borrow_mut();
            if slot.is_none() {
                *slot = Looper::new();
            }
            *slot
        })
    }
}

fn epoll_to_looper_events(events: u32) -> c_int {
    let mut out = 0;
    if events & EPOLLIN != 0 {
        out |= EVENT_INPUT;
    }
    if events & EPOLLOUT != 0 {
        out |= EVENT_OUTPUT;
    }
    if events & EPOLLERR != 0 {
        out |= EVENT_ERROR;
    }
    if events & EPOLLHUP != 0 {
        out |= EVENT_HANGUP;
    }
    out
}

/// Give the calling thread a looper. Android's framework prepares its UI
/// thread looper before application code runs; headless bring-up does the
/// same before `initializeNativeCode`.
pub fn prepare_for_current_thread() -> bool {
    Looper::prepare().is_some()
}

static QUIT_REQUESTED: AtomicBool = AtomicBool::new(false);

/// Ask the headless pump to stop at its next iteration.
pub fn request_quit() {
    QUIT_REQUESTED.store(true, Ordering::Release);
}

/// Whether a clean quit was requested (window close or control Shutdown).
pub fn quit_requested() -> bool {
    QUIT_REQUESTED.load(Ordering::Acquire)
}

static SIGNALLED: AtomicBool = AtomicBool::new(false);

const SIGINT: c_int = 2;
const SIGTERM: c_int = 15;

extern "C" {
    fn signal(signum: c_int, handler: usize) -> usize;
    #[link_name = "_exit"]
    fn libc_exit(status: c_int) -> !;
}

extern "C" fn on_terminating_signal(_sig: c_int) {
    if SIGNALLED.swap(true, Ordering::Relaxed) {
        // SAFETY: `_exit` is async-signal-safe by specification.
        unsafe { libc_exit(1) };
    }
}

fn install_signal_handlers() {
    // SAFETY: `signal` with a plain `extern "C" fn(c_int)` handler is the
    // oldest interface in C; the handler touches atomics and `_exit`.
    unsafe {
        signal(SIGTERM, on_terminating_signal as *const () as usize);
        signal(SIGINT, on_terminating_signal as *const () as usize);
    }
}

/// Pump the thread looper for `duration` (zero means until asked to stop),
/// driving the virtual GameActivity focus transition when a handle is given.
pub fn pump(duration: std::time::Duration, game_activity_handle: Option<i64>) {
    install_signal_handlers();
    let deadline = (!duration.is_zero()).then(|| std::time::Instant::now() + duration);
    let mut focus_reported: Option<bool> = None;
    let mut awake = super::stay_awake::StayAwake::new(std::time::Instant::now());

    while deadline.map_or(true, |d| std::time::Instant::now() < d) {
        if SIGNALLED.load(Ordering::Relaxed) || QUIT_REQUESTED.load(Ordering::Acquire) {
            break;
        }
        let inputs = if let Some(handle) = game_activity_handle {
            let focused = super::backend_focused().unwrap_or(true);
            if focus_reported != Some(focused) {
                let _ = tonic_linker_sys::game_activity::window_focus(handle, focused);
                focus_reported = Some(focused);
            }
            super::pump_input_events(handle)
        } else {
            super::display::drain_ipc_input(0)
        };
        if awake.due(inputs > 0, std::time::Instant::now()) {
            super::display::nudge_pointer(game_activity_handle.unwrap_or(0), &mut awake);
        }
        // Frame pacing (`--fps`) is applied in native `eglSwapBuffers` on the
        // render thread, never as a sleep in this pump. This thread also
        // delivers `Game.launch` and ticks cookies/game log, and delaying it
        // would stall ALooper wakeups, `DID_LOG_IN` and `HOME_PAGE_INTERACTIVE`
        // delivery. Keep the poll timeout bounded as before.
        looper_poll_once(
            50,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        );
        // Engine-side housekeeping runs on this thread, as it does in
        // Cordial: Android's UI thread is where Java answers Game.launch and
        // delivers session lifecycle callbacks, and `nativeAppBridgeV2StartGameWithParam`
        // must be called from it rather than a background helper thread.
        crate::cookies::flush_if_dirty();
        crate::game_log::poll();
        crate::deeplink::tick();
        crate::game_launch::tick();
        crate::graphics::tick_deferred_draw_skip();
    }
}

extern "C" fn looper_prepare(_opts: c_int) -> *mut c_void {
    super::trace(format_args!("ALooper_prepare"));
    Looper::prepare().map_or(std::ptr::null_mut(), |l| l as *const Looper as *mut c_void)
}

extern "C" fn looper_for_thread() -> *mut c_void {
    super::trace(format_args!("ALooper_forThread"));
    Looper::for_thread().map_or(std::ptr::null_mut(), |l| l as *const Looper as *mut c_void)
}

fn as_looper(p: *mut c_void) -> Option<&'static Looper> {
    // SAFETY: every pointer handed out came from a leaked Box that is never
    // freed, so a non-null one is always live.
    (!p.is_null()).then(|| unsafe { &*(p as *const Looper) })
}

extern "C" fn looper_acquire(looper: *mut c_void) {
    if let Some(l) = as_looper(looper) {
        l.refs.fetch_add(1, Ordering::Relaxed);
    }
}

extern "C" fn looper_release(looper: *mut c_void) {
    if let Some(l) = as_looper(looper) {
        l.refs.fetch_sub(1, Ordering::Relaxed);
    }
}

extern "C" fn looper_add_fd(
    looper: *mut c_void,
    fd: c_int,
    ident: c_int,
    events: c_int,
    callback: Option<extern "C" fn(c_int, c_int, *mut c_void) -> c_int>,
    data: *mut c_void,
) -> c_int {
    let Some(l) = as_looper(looper) else {
        return -1;
    };
    l.empty_zero_streak.store(0, Ordering::Relaxed);

    let mut epoll_events = 0;
    if events & EVENT_INPUT != 0 {
        epoll_events |= EPOLLIN;
    }
    if events & EVENT_OUTPUT != 0 {
        epoll_events |= EPOLLOUT;
    }

    let mut ev = EpollEvent {
        events: epoll_events,
        data: fd as u64,
    };
    // SAFETY: `l.epoll` is open, `fd` is the caller's, `ev` is live.
    if unsafe { epoll_ctl(l.epoll, EPOLL_CTL_ADD, fd, &mut ev) } < 0 {
        return -1;
    }

    {
        let mut regs = l.registrations.borrow_mut();
        regs.push(Registration {
            fd,
            ident: if callback.is_some() {
                POLL_CALLBACK
            } else {
                ident
            },
            callback,
            data,
        });
        l.stats.registered.store(regs.len(), Ordering::Relaxed);
        *l.stats
            .registered_detail
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = regs
            .iter()
            .map(|r| {
                format!(
                    "{}:{}:{}",
                    r.fd,
                    r.ident,
                    if r.callback.is_some() { "cb" } else { "-" }
                )
            })
            .collect::<Vec<_>>()
            .join(",");
    }
    1
}

extern "C" fn looper_remove_fd(looper: *mut c_void, fd: c_int) -> c_int {
    let Some(l) = as_looper(looper) else {
        return -1;
    };
    // SAFETY: EPOLL_CTL_DEL ignores the event argument.
    unsafe { epoll_ctl(l.epoll, EPOLL_CTL_DEL, fd, std::ptr::null_mut()) };
    let mut regs = l.registrations.borrow_mut();
    let before = regs.len();
    regs.retain(|r| r.fd != fd);
    l.stats.registered.store(regs.len(), Ordering::Relaxed);
    if regs.len() < before {
        1
    } else {
        0
    }
}

extern "C" fn looper_wake(looper: *mut c_void) {
    let Some(l) = as_looper(looper) else {
        return;
    };
    l.empty_zero_streak.store(0, Ordering::Relaxed);
    l.stats.wakes.fetch_add(1, Ordering::Relaxed);
    l.stats.last_wake_ms.store(clock_ms(), Ordering::Relaxed);
    let one: u64 = 1;
    // SAFETY: writing the eight bytes an eventfd requires to our own descriptor.
    unsafe { write(l.wake, &one as *const u64 as *const c_void, 8) };
}

fn block_forever() -> bool {
    static ON: OnceLock<bool> = OnceLock::new();
    *ON.get_or_init(|| {
        matches!(
            std::env::var("TONIC_LOOPER_BLOCK").as_deref(),
            Ok("1") | Ok("on")
        )
    })
}

extern "C" fn looper_poll_once(
    timeout_millis: c_int,
    out_fd: *mut c_int,
    out_events: *mut c_int,
    out_data: *mut *mut c_void,
) -> c_int {
    let Some(l) = Looper::for_thread() else {
        super::trace(format_args!("ALooper_pollOnce on a thread with no looper"));
        return POLL_ERROR;
    };
    l.stats.polls.fetch_add(1, Ordering::Relaxed);
    let instrumentation = census::on();
    if instrumentation {
        POLLS.fetch_add(1, Ordering::Relaxed);
    }
    let seat = instrumentation.then(census::slot).flatten();
    if let Some(s) = seat {
        census::bump(&s.calls);
        census::bump(match timeout_millis {
            t if t < 0 => &s.t_block,
            0 => &s.t_zero,
            1..=9 => &s.t_short,
            _ => &s.t_long,
        });
    } else if instrumentation {
        census::bump(&census::OVERFLOW);
    }

    let requested_block = timeout_millis < 0;
    let effective_timeout = if requested_block && !block_forever() {
        BLOCK_CEILING_MS
    } else {
        timeout_millis
    };

    let backoff_ns = zero_timeout_coalesce_ns();
    if timeout_millis == 0
        && backoff_ns > 0
        && l.empty_zero_streak.load(Ordering::Relaxed) >= IDLE_SPIN_THRESHOLD
    {
        POLLS_COALESCED.fetch_add(1, Ordering::Relaxed);
        let ts = Timespec {
            tv_sec: 0,
            tv_nsec: backoff_ns as i64,
        };
        // SAFETY: a plain relative sleep on this thread; the struct is
        // fully initialised and the call cannot fail in a way that matters.
        unsafe { nanosleep(&ts, std::ptr::null_mut()) };
    }

    let mut events = [EpollEvent { events: 0, data: 0 }; 16];
    // SAFETY: `events` is a live array of the length passed.
    let n = unsafe {
        epoll_wait(
            l.epoll,
            events.as_mut_ptr(),
            events.len() as c_int,
            effective_timeout,
        )
    };
    if n < 0 {
        return POLL_ERROR;
    }
    if timeout_millis == 0 {
        if n == 0 {
            l.empty_zero_streak.fetch_add(1, Ordering::Relaxed);
        } else {
            l.empty_zero_streak.store(0, Ordering::Relaxed);
        }
    }
    if n > 0 {
        l.stats.events.fetch_add(1, Ordering::Relaxed);
        l.stats.last_event_ms.store(clock_ms(), Ordering::Relaxed);
    }
    if n == 0 {
        if let Some(s) = seat {
            census::bump(&s.r_empty);
        }
        if requested_block {
            BLOCK_EXPIRED.fetch_add(1, Ordering::Relaxed);
        }
        return POLL_TIMEOUT;
    }

    for ev in events.iter().take(n as usize) {
        let fd = ev.data as c_int;

        if fd == l.wake {
            let mut sink = 0u64;
            // SAFETY: draining the eight bytes written by looper_wake.
            unsafe { read(l.wake, &mut sink as *mut u64 as *mut c_void, 8) };
            if let Some(s) = seat {
                census::bump(&s.r_wake);
            }
            return POLL_WAKE;
        }

        let (ident, callback, data) = {
            let regs = l.registrations.borrow();
            match regs.iter().find(|r| r.fd == fd) {
                Some(r) => (r.ident, r.callback, r.data),
                None => {
                    if let Some(s) = seat {
                        census::bump(&s.r_unclaimed);
                        s.last_unclaimed_fd.store(fd as u64, Ordering::Relaxed);
                    }
                    continue;
                }
            }
        };
        let looper_events = epoll_to_looper_events(ev.events);

        if let Some(cb) = callback {
            if cb(fd, looper_events, data) == 0 {
                looper_remove_fd(l as *const Looper as *mut c_void, fd);
            }
            if let Some(s) = seat {
                census::bump(&s.r_callback);
            }
            return POLL_CALLBACK;
        }

        if !out_fd.is_null() {
            // SAFETY: caller-provided out-parameters, checked for null.
            unsafe { *out_fd = fd };
        }
        if !out_events.is_null() {
            // SAFETY: as above.
            unsafe { *out_events = looper_events };
        }
        if !out_data.is_null() {
            // SAFETY: as above.
            unsafe { *out_data = data };
        }
        if let Some(s) = seat {
            census::bump(&s.r_ident);
        }
        return ident;
    }

    POLL_TIMEOUT
}

pub fn overrides() -> Vec<(&'static str, *mut c_void)> {
    macro_rules! f {
        ($name:literal, $fn:expr) => {
            ($name, $fn as *const () as *mut c_void)
        };
    }
    vec![
        f!("ALooper_prepare", looper_prepare),
        f!("ALooper_forThread", looper_for_thread),
        f!("ALooper_acquire", looper_acquire),
        f!("ALooper_release", looper_release),
        f!("ALooper_addFd", looper_add_fd),
        f!("ALooper_removeFd", looper_remove_fd),
        f!("ALooper_pollOnce", looper_poll_once),
        f!("ALooper_wake", looper_wake),
    ]
}

#[cfg(test)]
mod tests {
    extern "C" {
        fn close(fd: c_int) -> c_int;
        fn pipe(fds: *mut c_int) -> c_int;
    }

    use super::*;

    fn read_one(fd: c_int) -> u8 {
        let mut b = 0u8;
        // SAFETY: `fd` is the test pipe read end and `b` is one byte.
        let n = unsafe { read(fd, &mut b as *mut u8 as *mut c_void, 1) };
        assert_eq!(n, 1);
        b
    }

    #[test]
    fn epoll_event_matches_glibc_layout_for_this_architecture() {
        // glibc's bits/epoll.h packs epoll_event only on x86_64 (12 bytes);
        // aarch64 uses the natural 16-byte layout. Getting this wrong reads
        // every event at the wrong stride/offset without failing to compile.
        #[cfg(target_arch = "x86_64")]
        assert_eq!(std::mem::size_of::<EpollEvent>(), 12);
        #[cfg(not(target_arch = "x86_64"))]
        assert_eq!(std::mem::size_of::<EpollEvent>(), 16);
    }

    #[test]
    fn a_readable_fd_is_reported_with_its_ident() {
        let looper = Looper::prepare().expect("looper");
        let mut fds = [0; 2];
        // SAFETY: `fds` is a live two-int array.
        assert_eq!(unsafe { pipe(fds.as_mut_ptr()) }, 0);
        let ptr = looper as *const Looper as *mut c_void;
        assert_eq!(
            looper_add_fd(ptr, fds[0], 0x1234, EVENT_INPUT, None, std::ptr::null_mut()),
            1
        );
        let byte = 7u8;
        // SAFETY: writing one byte to the test pipe.
        let written = unsafe { write(fds[1], &byte as *const u8 as *const c_void, 1) };
        assert_eq!(written, 1);
        let (mut fd, mut events) = (-1, 0);
        let mut data = std::ptr::null_mut();
        let ret = looper_poll_once(100, &mut fd, &mut events, &mut data as *mut *mut c_void);
        assert_eq!(ret, 0x1234);
        assert_eq!(fd, fds[0]);
        assert_ne!(events & EVENT_INPUT, 0);
        assert_eq!(read_one(fds[0]), byte);
        assert_eq!(looper_remove_fd(ptr, fds[0]), 1);
        // SAFETY: closing descriptors this test opened.
        unsafe {
            close(fds[0]);
            close(fds[1]);
        }
    }

    #[test]
    fn a_wake_returns_poll_wake() {
        let looper = Looper::prepare().expect("looper");
        let ptr = looper as *const Looper as *mut c_void;
        looper_wake(ptr);
        let ret = looper_poll_once(
            100,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        );
        assert_eq!(ret, POLL_WAKE);
    }

    #[test]
    fn a_timeout_returns_poll_timeout() {
        let _looper = Looper::prepare().expect("looper");
        assert_eq!(
            looper_poll_once(
                0,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                std::ptr::null_mut()
            ),
            POLL_TIMEOUT
        );
    }
}
