//! Keeps an unattended client in its game.
//!
//! Roblox disconnects a player after 20 minutes without input (error 278).
//! After [`QUIET`] without any, this moves the pointer one pixel, and back
//! again the next time. It presses nothing, so it cannot use an item, open a
//! menu or type. Real input restarts the wait, so nothing is sent while
//! somebody is playing.
//!
//! It runs inside the pump because that lives exactly as long as the game,
//! with or without a dashboard, and already wakes up often enough.

use std::time::{Duration, Instant};

/// Half of Roblox's limit, so a late tick on a client with little CPU time
/// still lands well inside it.
pub const QUIET: Duration = Duration::from_secs(10 * 60);

#[derive(Debug)]
pub struct StayAwake {
    last_input: Instant,
    forward: bool,
}

impl StayAwake {
    pub fn new(now: Instant) -> Self {
        Self {
            last_input: now,
            forward: true,
        }
    }

    /// Whether to nudge the pointer on this tick. `had_input` says whether
    /// real input arrived on it.
    pub fn due(&mut self, had_input: bool, now: Instant) -> bool {
        if had_input {
            self.last_input = now;
            return false;
        }
        if now.saturating_duration_since(self.last_input) < QUIET {
            return false;
        }
        self.last_input = now;
        true
    }

    /// Where to move the pointer from `at`: one pixel sideways, in alternating
    /// directions so it never wanders off, and never outside the canvas.
    pub fn nudge(&mut self, at: (f32, f32), width: i32) -> (f32, f32) {
        let (x, y) = at;
        let right_edge = (width - 1).max(1) as f32;
        let step = if self.forward { 1.0 } else { -1.0 };
        self.forward = !self.forward;
        let moved = x + step;
        let x = if (0.0..=right_edge).contains(&moved) {
            moved
        } else {
            x - step
        };
        (x, y)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const TICK: Duration = Duration::from_millis(50);

    #[test]
    fn an_idle_client_is_nudged_once_per_quiet_period() {
        let start = Instant::now();
        let mut awake = StayAwake::new(start);
        assert!(!awake.due(false, start));
        assert!(!awake.due(false, start + QUIET - TICK));
        assert!(awake.due(false, start + QUIET));
        assert!(!awake.due(false, start + QUIET + TICK));
        assert!(!awake.due(false, start + QUIET * 2 - TICK));
        assert!(awake.due(false, start + QUIET * 2));
    }

    #[test]
    fn real_input_restarts_the_wait() {
        let start = Instant::now();
        let mut awake = StayAwake::new(start);
        let played = start + QUIET - TICK;
        assert!(!awake.due(true, played));
        assert!(!awake.due(false, start + QUIET));
        assert!(!awake.due(false, played + QUIET - TICK));
        assert!(awake.due(false, played + QUIET));
    }

    #[test]
    fn a_client_that_was_frozen_is_nudged_once_not_once_per_missed_period() {
        let start = Instant::now();
        let mut awake = StayAwake::new(start);
        let thawed = start + QUIET * 5;
        assert!(awake.due(false, thawed));
        assert!(!awake.due(false, thawed + TICK));
    }

    #[test]
    fn nudges_alternate_and_stay_on_the_canvas() {
        let mut awake = StayAwake::new(Instant::now());
        let there = awake.nudge((640.0, 360.0), 1280);
        assert_eq!(there, (641.0, 360.0));
        assert_eq!(awake.nudge(there, 1280), (640.0, 360.0));
        // Every nudge really moves, including in a corner.
        for x in [0.0, 1279.0] {
            for _ in 0..2 {
                let (moved, y) = awake.nudge((x, 0.0), 1280);
                assert_eq!(((moved - x).abs(), y), (1.0, 0.0));
                assert!((0.0..=1279.0).contains(&moved));
            }
        }
    }
}
