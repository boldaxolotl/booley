//! Text and JSON rendering of typed query results to caller-supplied writers.

use std::io::{self, BufWriter, Write};

use serde::Serialize;

use crate::output::{merge_warnings, write_json, EnvelopeMeta};
use crate::ExtractConfig;

use super::diagnostics::{exit_with, report_or_exit, Diagnostics, QueryError};

/// A typed query result the shared renderers write.
pub(super) trait QueryResult {
    /// The envelope's `command`.
    const COMMAND: &'static str;
    /// The envelope's `data`.
    type Data: Serialize;
    /// Whether a failed stderr write in text mode panics, as `eprintln!`
    /// does, or is ignored.
    const TEXT_STDERR_PANICS: bool = true;
    /// Text mode: the rows to `out`, the stderr lines that belong to them to `err`.
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()>;
    /// JSON mode: the stderr lines written before the envelope.
    fn write_json_err(&self, _err: &mut dyn Write) -> io::Result<()> {
        Ok(())
    }
    /// A total miss the result still renders (JSON consumers get the
    /// envelope); the CLI exits 2 with it afterwards.
    fn miss(&self) -> Option<&QueryError> {
        None
    }
    /// JSON mode: the `data` and the envelope metadata.
    fn into_json(self) -> (Self::Data, EnvelopeMeta);
}

/// The envelope metadata of a query: `warnings` first, then the query
/// context's warnings not already among them, and the context's clock and
/// reset facts.
pub(super) fn query_meta(cfg: &ExtractConfig, warnings: Vec<String>) -> EnvelopeMeta {
    EnvelopeMeta {
        warnings: merge_warnings(warnings, &cfg.warnings),
        clock_regularity: cfg.clock_regularity.clone(),
        clock_stopped: cfg.clock_stopped.clone(),
        reset: cfg.reset_report.clone(),
    }
}

/// Write `result` in the output mode.
pub(super) fn render<R: QueryResult>(
    result: R,
    json_format: bool,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> io::Result<()> {
    if json_format {
        let written = result.write_json_err(err);
        let (data, meta) = result.into_json();
        let envelope = write_json(out, R::COMMAND, data, meta);
        written.and(envelope)
    } else {
        result.write_text(out, err)
    }
}

/// CLI facade: write the collected diagnostics for the mode, then render the
/// result to stdout and stderr, or report the error and exit 2. A result with a
/// `miss` is rendered first, then reported.
pub(super) fn print_or_exit<R: QueryResult>(
    diagnostics: &Diagnostics,
    json_format: bool,
    result: Result<R, QueryError>,
) {
    let result = report_or_exit(diagnostics, json_format, result);
    let miss = result.miss().cloned();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    // A failed stdout write is ignored; a failed stderr write panics, except
    // in the text mode of a result that opts out.
    let mut err: Box<dyn Write> = if !json_format && !R::TEXT_STDERR_PANICS {
        Box::new(io::stderr())
    } else {
        Box::new(PanickingStderr)
    };
    let _ = render(result, json_format, &mut out, &mut err);
    let _ = out.flush();
    if let Some(error) = miss {
        exit_with(&error);
    }
}

/// Stderr whose failed write panics, as `eprintln!` does, so a query that
/// writes through it and fails exits 101.
struct PanickingStderr;

impl Write for PanickingStderr {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        if let Err(error) = io::stderr().write_all(buf) {
            panic!("failed printing to stderr: {error}");
        }
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        io::stderr().flush()
    }
}
