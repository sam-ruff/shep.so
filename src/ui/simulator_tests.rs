//! Fast headless UI scenarios built on `iced_test`.
//!
//! Each scenario runs the real `App` against the demo engine and its in-memory
//! fixture store, and delivers input through the real widget tree. See
//! `docs/agents/simulator-tests.md` for what belongs here rather than in the
//! native MCP suite.
use super::*;

/// Declares each listed scenario as a test run by `harness::run`.
macro_rules! scenarios {
    ($($name:ident),+ $(,)?) => {
        mod scenarios {
            $(
                #[test]
                fn $name() {
                    super::super::harness::run(super::$name);
                }
            )+
        }
    };
}

mod calendar;
mod formatting;
mod harness;
mod mail;
mod preferences;
#[cfg(target_os = "linux")]
mod real_mail;
#[cfg(target_os = "linux")]
mod real_server;
mod shortcuts;
mod sync_notice;
mod text_editing;

use harness::Harness;
