//! `bwave gui`: hand the arguments to Booley's Waveform Viewer helper.
//!
//! The helper is `python3 -m booley.bwave.gui_view`, the module the Booley wrapper's `gui`
//! also runs, so both print the same URL, messages, and exit status.

use std::ffi::OsString;
use std::process::{self, Command};

/// Run the helper with *args* and inherited streams; never returns.
pub(crate) fn run(args: &[OsString]) -> ! {
    let mut command = Command::new("python3");
    command.args(["-m", "booley.bwave.gui_view"]).args(args);
    #[cfg(unix)]
    {
        // Replace this process: output and exit status, a signal death included, are the helper's.
        use std::os::unix::process::CommandExt;
        fail(&command.exec())
    }
    #[cfg(not(unix))]
    match command.status() {
        Ok(status) => process::exit(status.code().unwrap_or(1)),
        Err(error) => fail(&error),
    }
}

fn fail(error: &std::io::Error) -> ! {
    eprintln!("ERROR: bwave gui runs Booley's Waveform Viewer helper with python3: {error}");
    process::exit(1)
}
