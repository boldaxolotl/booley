//! Text and JSON rendering of typed query results to caller-supplied writers.

use std::io::{self, BufWriter, Write};

use serde::Serialize;

use crate::output::{merge_warnings, write_json, EnvelopeMeta};
use crate::ExtractConfig;

use super::diagnostics::{Diagnostics, QueryError, Shown};

/// A typed query result the shared renderers write.
pub(super) trait QueryResult {
    /// The envelope's `command`.
    const COMMAND: &'static str;
    /// The envelope's `data`.
    type Data: Serialize;
    /// Whether a failed stderr write in text mode panics, as `eprintln!`
    /// does, or is ignored.
    const TEXT_STDERR_PANICS: bool = true;
    /// Whether a failed stderr write in JSON mode panics or is ignored.
    const JSON_STDERR_PANICS: bool = true;
    /// Text mode: the rows to `out`, the stderr lines that belong to them to `err`.
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()>;
    /// JSON mode: the stderr lines written before the envelope.
    fn write_json_err(&self, _err: &mut dyn Write) -> io::Result<()> {
        Ok(())
    }
    /// JSON mode: the stderr text written after the envelope, one or more lines.
    fn json_trailer(&self) -> Option<String> {
        None
    }
    /// JSON mode: the `data` and the envelope metadata.
    fn into_json(self) -> (Self::Data, EnvelopeMeta);
}

/// A typed query result with a text form only.
pub(super) trait TextResult {
    /// The rows to `out`, the stderr lines that belong to them to `err`.
    /// A failed stdout write does not stop the later writes and is returned.
    /// Each implementation picks, per stderr line, whether a failed write
    /// panics ([`write_line_or_panic`]) or is ignored.
    fn write_text(&self, out: &mut dyn Write, err: &mut dyn Write) -> io::Result<()>;
}

/// CLI facade: write the collected text diagnostics, then the result to
/// stdout (buffered) and stderr, or report the error and exit 2.
pub(super) fn print_text_or_exit<R: TextResult>(
    diagnostics: &Diagnostics,
    result: Result<R, QueryError>,
) {
    print_diagnostics(diagnostics, false);
    let result = result.unwrap_or_else(|error| exit_with(&error));
    let mut out = BufWriter::new(io::stdout().lock());
    // A failed stdout write is ignored.
    let _ = result.write_text(&mut out, &mut io::stderr());
    let _ = out.flush();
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
        let trailer = result.json_trailer();
        let (data, meta) = result.into_json();
        let mut envelope = write_json(out, R::COMMAND, data, meta);
        if let Some(line) = trailer {
            // The envelope is out before a failing stderr can end the run.
            let flushed = out.flush();
            envelope = envelope.and(flushed).and(writeln!(err, "{line}"));
        }
        written.and(envelope)
    } else {
        result.write_text(out, err)
    }
}

/// Write `line` to `err`, panicking on failure as `eprintln!` does, for a
/// writer whose failures are otherwise ignored.
pub(super) fn write_line_or_panic(err: &mut dyn Write, line: &str) {
    if let Err(error) = writeln!(err, "{line}") {
        panic!("failed printing to stderr: {error}");
    }
}

/// A query error, with the result JSON consumers still get on stdout before
/// it.
pub(super) struct Failed<R> {
    pub(super) error: QueryError,
    pub(super) json: Option<Box<R>>,
}

impl<R> From<QueryError> for Failed<R> {
    fn from(error: QueryError) -> Self {
        Self { error, json: None }
    }
}

/// CLI facade: write the collected diagnostics for the mode, then render the
/// result to stdout and stderr; on an error, render its JSON result in JSON
/// mode, then report the error and exit 2.
pub(super) fn print_or_exit<R: QueryResult, E: Into<Failed<R>>>(
    diagnostics: &Diagnostics,
    json_format: bool,
    result: Result<R, E>,
) {
    print_diagnostics(diagnostics, json_format);
    let Failed { error, json } = match result {
        Ok(result) => return print(result, json_format),
        Err(failed) => failed.into(),
    };
    if let Some(result) = json.filter(|_| json_format) {
        print(*result, json_format);
    }
    exit_with(&error);
}

/// Render `result` to stdout and stderr.
fn print<R: QueryResult>(result: R, json_format: bool) {
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    // A failed stdout write is ignored; a failed stderr write panics, unless
    // the result opts out for the mode.
    let panics = if json_format {
        R::JSON_STDERR_PANICS
    } else {
        R::TEXT_STDERR_PANICS
    };
    let mut err: Box<dyn Write> = if panics {
        Box::new(PanickingStderr)
    } else {
        Box::new(io::stderr())
    };
    let _ = render(result, json_format, &mut out, &mut err);
    let _ = out.flush();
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

/// Write `diagnostics.lines(json_format)` to stderr.
///
/// A failed write panics on a `Text` line and is ignored on a `TextUnchecked`
/// or `Both` line, so a query with an unwritable stderr keeps its exit code.
fn print_diagnostics(diagnostics: &Diagnostics, json_format: bool) {
    if json_format {
        return print_lines(&diagnostics.lines(json_format));
    }
    for (shown, line) in &diagnostics.0 {
        match shown {
            Shown::Text => eprintln!("{line}"),
            Shown::TextUnchecked | Shown::Both => print_lines(&[line]),
        }
    }
}

fn print_lines<S: AsRef<str>>(lines: &[S]) {
    let mut err = BufWriter::new(io::stderr().lock());
    for line in lines {
        let _ = writeln!(err, "{}", line.as_ref());
    }
    let _ = err.flush();
}

/// Print the error's lines and exit 2.
///
/// A failed write is ignored on a total miss and panics on every other error.
fn exit_with(error: &QueryError) -> ! {
    let lines = error.lines();
    match error {
        QueryError::NoSignalMatch { .. } => print_lines(&lines),
        QueryError::BadPattern(_)
        | QueryError::InvalidInput(_)
        | QueryError::TimeOutOfRange { .. }
        | QueryError::BadVirtual { .. } => lines.iter().for_each(|line| eprintln!("{line}")),
    }
    std::process::exit(2);
}
