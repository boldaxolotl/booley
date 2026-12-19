//! VCD header parser and shared VCD parse/skip types.

use std::collections::HashMap;
use std::fmt;
use std::io::{self, BufRead};

use memchr::memmem;

use crate::signal::SignalMeta;

/// Parsed VCD header information.
#[derive(Debug)]
pub struct VcdHeader {
    /// All signal declarations found in VCD
    pub signals: Vec<SignalMeta>,
    /// Map from signal ID to indices in `signals` vec (supports aliases)
    pub id_to_indices: HashMap<String, Vec<usize>>,
    /// Conversion factor: ticks * ticks_to_ns = nanoseconds
    pub ticks_to_ns: f64,
    /// Authoritative decimal seconds exponent for exact input conversion.
    pub timescale_exponent: Option<i8>,
    /// Raw timescale string (e.g. "1ns")
    pub timescale_str: String,
    /// Absolute input byte offset immediately after `$enddefinitions $end`.
    pub body_offset: u64,
    /// Line-start offset of a final header line that has no trailing newline
    /// (the input ends inside the header, so no body follows).
    pub unterminated_final_line: Option<u64>,
}

/// Value-change lines of one kind a VCD body pass skipped.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SkippedLines {
    pub count: u64,
    /// Smallest line-start offset among the skipped lines.
    pub first_offset: Option<u64>,
}

impl SkippedLines {
    pub(crate) fn record(&mut self, offset: u64) {
        self.count += 1;
        self.first_offset = Some(self.first_offset.map_or(offset, |old| old.min(offset)));
    }

    pub(crate) fn merge(&mut self, other: &SkippedLines) {
        self.count += other.count;
        self.first_offset = match (self.first_offset, other.first_offset) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        };
    }
}

/// Value-change lines a VCD body pass could not use (#5058).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SkippedValueChanges {
    pub malformed: SkippedLines,
    pub undeclared: SkippedLines,
    /// Line-start offset of a final line with no trailing newline.
    pub unterminated_final_line: Option<u64>,
}

impl SkippedValueChanges {
    pub(crate) fn skip_malformed(&mut self, offset: u64) {
        self.malformed.record(offset);
    }

    /// An identifier that is empty or only spaces and tabs is malformed;
    /// any other identifier the header does not declare is undeclared.
    pub(crate) fn skip_unresolved(&mut self, id: &[u8], offset: u64) {
        if id.iter().all(|byte| matches!(byte, b' ' | b'\t')) {
            self.malformed.record(offset);
        } else {
            self.undeclared.record(offset);
        }
    }

    pub(crate) fn merge(&mut self, other: &SkippedValueChanges) {
        self.malformed.merge(&other.malformed);
        self.undeclared.merge(&other.undeclared);
        if other.unterminated_final_line.is_some() {
            self.unterminated_final_line = other.unterminated_final_line;
        }
    }

    /// Print one stderr line per kind that occurred.
    pub(crate) fn warn(&self) {
        if let Some(first) = self.malformed.first_offset {
            eprintln!(
                "WARNING: {} malformed value-change line(s) skipped (first at byte {first})",
                self.malformed.count
            );
        }
        if let Some(first) = self.undeclared.first_offset {
            eprintln!(
                "WARNING: {} value change(s) for an identifier the header does not declare \
                 skipped (first at byte {first})",
                self.undeclared.count
            );
        }
        if let Some(offset) = self.unterminated_final_line {
            eprintln!(
                "WARNING: input does not end with a newline; the final line (byte {offset}) \
                 may be a truncated record"
            );
        }
    }
}

/// Why a VCD timestamp token could not be decoded.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TimestampError {
    MissingDigits,
    Overflow,
    TrailingCharacters,
}

impl fmt::Display for TimestampError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let message = match self {
            TimestampError::MissingDigits => "timestamp has no digits",
            TimestampError::Overflow => "timestamp exceeds u64",
            TimestampError::TrailingCharacters => "timestamp has trailing characters",
        };
        f.write_str(message)
    }
}

/// A fatal error encountered while reading or validating a VCD stream.
#[derive(Debug)]
pub enum VcdParseError {
    Read {
        section: &'static str,
        offset: u64,
        source: io::Error,
    },
    InvalidTimestamp {
        offset: u64,
        text: String,
        reason: TimestampError,
    },
    Cancelled {
        section: &'static str,
        offset: u64,
    },
    Chunk {
        sequence: u64,
        source: Box<VcdParseError>,
    },
    Worker {
        message: String,
    },
    /// A `$enddefinitions` line in the VCD body: the dump was reopened.
    SecondHeader {
        offset: u64,
    },
}

impl fmt::Display for VcdParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            VcdParseError::Read {
                section,
                offset,
                source,
            } => write!(f, "VCD {section} read failed at byte {offset}: {source}"),
            VcdParseError::InvalidTimestamp {
                offset,
                text,
                reason,
            } => write!(
                f,
                "invalid VCD timestamp at byte {offset} ({text:?}): {reason}"
            ),
            VcdParseError::Cancelled { section, offset } => {
                write!(f, "VCD {section} processing cancelled at byte {offset}")
            }
            VcdParseError::Chunk { sequence, source } => {
                write!(f, "VCD chunk {sequence} failed: {source}")
            }
            VcdParseError::Worker { message } => write!(f, "VCD worker failed: {message}"),
            VcdParseError::SecondHeader { offset } => write!(
                f,
                "input holds a second VCD header; was the dump reopened? (byte {offset})"
            ),
        }
    }
}

impl std::error::Error for VcdParseError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            VcdParseError::Read { source, .. } => Some(source),
            VcdParseError::Chunk { source, .. } => Some(source.as_ref()),
            VcdParseError::InvalidTimestamp { .. }
            | VcdParseError::Cancelled { .. }
            | VcdParseError::Worker { .. }
            | VcdParseError::SecondHeader { .. } => None,
        }
    }
}

/// Parse the VCD header up to $enddefinitions.
/// Returns VcdHeader with signal metadata, timescale, and body offset.
pub fn try_parse_header(reader: &mut impl BufRead) -> Result<VcdHeader, VcdParseError> {
    let mut signals = Vec::new();
    let mut id_to_indices: HashMap<String, Vec<usize>> = HashMap::new();
    let mut scope_stack: Vec<String> = Vec::new();
    let mut ticks_to_ns: f64 = 1.0;
    let mut timescale_exponent = Some(-9);
    let mut timescale_str = String::from("1ns");

    let mut line_buf = String::new();
    // Accumulate multi-line tokens (VCD allows tokens to span lines)
    let mut token_buf = String::new();
    let mut byte_offset = 0u64;
    let mut unterminated_final_line: Option<u64> = None;

    loop {
        line_buf.clear();
        let bytes_read = match reader.read_line(&mut line_buf) {
            Ok(0) => break,
            Err(source) => {
                return Err(VcdParseError::Read {
                    section: "header",
                    offset: byte_offset,
                    source,
                });
            }
            Ok(bytes_read) => bytes_read,
        };
        byte_offset += bytes_read as u64;
        unterminated_final_line =
            (!line_buf.ends_with('\n')).then(|| byte_offset - bytes_read as u64);
        let line = line_buf.trim_end_matches(|c| c == '\n' || c == '\r');

        // Accumulate tokens -- VCD allows multi-line $var, $timescale, etc.
        if !token_buf.is_empty() || line.contains('$') {
            if token_buf.is_empty() {
                token_buf = line.to_string();
            } else {
                token_buf.push(' ');
                token_buf.push_str(line);
            }

            // Process complete tokens (containing standalone $end)
            // Must match $end as a complete token -- not inside $enddefinitions
            while let Some(end_pos) = find_standalone_end(token_buf.as_bytes()) {
                let token = token_buf[..end_pos].trim().to_string();
                token_buf = token_buf[end_pos + 4..].to_string();

                if token.starts_with("$enddefinitions") {
                    // Done with header
                    return Ok(VcdHeader {
                        signals,
                        id_to_indices,
                        ticks_to_ns,
                        timescale_exponent,
                        timescale_str,
                        body_offset: byte_offset,
                        unterminated_final_line,
                    });
                } else if token.starts_with("$scope") {
                    // $scope module <name>
                    let parts: Vec<&str> = token.split_whitespace().collect();
                    if parts.len() >= 3 {
                        scope_stack.push(parts[2].to_string());
                    }
                } else if token.starts_with("$upscope") {
                    scope_stack.pop();
                } else if token.starts_with("$var") {
                    // $var <type> <width> <id> <name> [bit_range]
                    let parts: Vec<&str> = token.split_whitespace().collect();
                    if parts.len() >= 5 {
                        let var_type = parts[1].to_string();
                        let width: u32 = parts[2].parse().unwrap_or(0);
                        let id = parts[3].to_string();
                        let leaf_name = parts[4].to_string();

                        // Build full hierarchical name
                        let full_name = if scope_stack.is_empty() {
                            leaf_name.clone()
                        } else {
                            format!("{}.{}", scope_stack.join("."), leaf_name)
                        };

                        // Append bit range if present in $var (e.g. [7:0])
                        // No space before bracket -- matches vcdvcd behavior
                        let full_name = if parts.len() >= 6 && parts[5].starts_with('[') {
                            format!("{}{}", full_name, parts[5])
                        } else {
                            full_name
                        };

                        let idx = signals.len();
                        signals.push(SignalMeta {
                            name: full_name,
                            id: id.clone(),
                            width,
                            var_type,
                        });
                        id_to_indices.entry(id).or_insert_with(Vec::new).push(idx);
                    }
                } else if token.starts_with("$timescale") {
                    // $timescale <value><unit>
                    let ts_text = token.trim_start_matches("$timescale").trim();
                    timescale_str = ts_text.to_string();
                    ticks_to_ns = parse_timescale(ts_text);
                    timescale_exponent = Some(timescale_to_exponent(ts_text));
                }
            }
            continue;
        }
    }

    // If we get here, $enddefinitions was never found
    Ok(VcdHeader {
        signals,
        id_to_indices,
        ticks_to_ns,
        timescale_exponent,
        timescale_str,
        body_offset: byte_offset,
        unterminated_final_line,
    })
}

/// Parse a VCD header from a trusted reader.
///
/// Production input paths should call [`try_parse_header`] so I/O failures can
/// be reported to the user. This convenience wrapper keeps in-memory callers
/// concise while still failing loudly instead of treating an error as EOF.
pub fn parse_header(reader: &mut impl BufRead) -> VcdHeader {
    try_parse_header(reader).expect("failed to read VCD header")
}

/// Normalize permissively using the historical FST import policy.
/// "10ps" -> -11; unsupported factors or units use 1 or ns respectively.
pub(crate) fn timescale_to_exponent(ts: &str) -> i8 {
    let ts = ts.trim();
    let digits: String = ts.chars().take_while(|c| c.is_ascii_digit()).collect();
    let unit = ts[digits.len()..].trim();
    let factor_exp: i8 = match digits.as_str() {
        "1" | "" => 0,
        "10" => 1,
        "100" => 2,
        _ => 0,
    };
    let unit_exp: i8 = match unit {
        "s" => 0,
        "ms" => -3,
        "us" => -6,
        "ns" => -9,
        "ps" => -12,
        "fs" => -15,
        _ => -9,
    };
    unit_exp + factor_exp
}

/// Parse timescale string to ns conversion factor.
/// E.g. "1ns" -> 1.0, "1ps" -> 0.001, "10ns" -> 10.0
fn parse_timescale(s: &str) -> f64 {
    let s = s.trim();
    // Split into numeric part and unit
    let (num_str, unit) = split_timescale(s);
    let num: f64 = num_str.parse().unwrap_or(1.0);

    let unit_to_ns = match unit {
        "fs" => 1e-6,
        "ps" => 1e-3,
        "ns" => 1.0,
        "us" => 1e3,
        "ms" => 1e6,
        "s" => 1e9,
        _ => 1.0, // default to ns
    };

    num * unit_to_ns
}

/// Find the position of a standalone `$end` token in the buffer.
/// Must NOT match inside `$enddefinitions`: after `$end` comes the end of
/// the text, a space, a tab, CR, LF or `$`.
pub(crate) fn find_standalone_end(s: &[u8]) -> Option<usize> {
    let mut start = 0;
    while let Some(pos) = memmem::find(&s[start..], b"$end") {
        let abs_pos = start + pos;
        let after = abs_pos + 4;
        let is_standalone = s
            .get(after)
            .is_none_or(|next| matches!(next, b' ' | b'\t' | b'\n' | b'\r' | b'$'));
        if is_standalone {
            return Some(abs_pos);
        }
        start = after;
    }
    None
}

/// Whether a body line leaves a multi-line `$comment` block open. `in_comment`
/// is the state before the line: a block opens at a line starting with
/// `$comment` and closes at the next line holding a standalone `$end`.
pub(crate) fn body_comment_continues(line: &[u8], in_comment: bool) -> bool {
    if !in_comment && !line.starts_with(b"$comment") {
        return false;
    }
    find_standalone_end(line).is_none()
}

fn split_timescale(s: &str) -> (&str, &str) {
    // Find where letters start
    let idx = s.find(|c: char| c.is_alphabetic()).unwrap_or(s.len());
    let num = s[..idx].trim();
    let unit = s[idx..].trim();
    if num.is_empty() {
        ("1", unit)
    } else {
        (num, unit)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{self, Read};

    struct ErrorReader;

    impl Read for ErrorReader {
        fn read(&mut self, _buf: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("injected read error"))
        }
    }

    impl BufRead for ErrorReader {
        fn fill_buf(&mut self) -> io::Result<&[u8]> {
            Err(io::Error::other("injected read error"))
        }

        fn consume(&mut self, _amount: usize) {}
    }

    #[test]
    fn header_read_error_is_not_eof() {
        let error = try_parse_header(&mut ErrorReader).unwrap_err();
        assert!(matches!(
            error,
            VcdParseError::Read {
                section: "header",
                offset: 0,
                ..
            }
        ));
    }

    #[test]
    fn test_parse_timescale() {
        assert!((parse_timescale("1ns") - 1.0).abs() < 1e-10);
        assert!((parse_timescale("1ps") - 0.001).abs() < 1e-10);
        assert!((parse_timescale("10ns") - 10.0).abs() < 1e-10);
        assert!((parse_timescale("1us") - 1000.0).abs() < 1e-10);
    }

    #[test]
    fn test_parse_header_basic() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 \" rstn $end
$var wire 8 # data [7:0] $end
$upscope $end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);

        assert_eq!(header.signals.len(), 3);
        assert_eq!(header.signals[0].name, "tb.dut.clk");
        assert_eq!(header.signals[0].id, "!");
        assert_eq!(header.signals[0].width, 1);
        assert_eq!(header.signals[1].name, "tb.dut.rstn");
        assert_eq!(header.signals[2].name, "tb.dut.data[7:0]");
        assert_eq!(header.signals[2].width, 8);
        assert!((header.ticks_to_ns - 1.0).abs() < 1e-10);
    }

    // ---- Regression: $scope begin / $scope task / $scope function ----

    #[test]
    fn test_parse_header_scope_types() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$scope begin gen_block $end
$var wire 1 ! sig_a $end
$upscope $end
$scope task my_task $end
$var wire 1 \" sig_b $end
$upscope $end
$scope function my_func $end
$var wire 1 # sig_c $end
$upscope $end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);

        assert_eq!(header.signals.len(), 3);
        assert_eq!(header.signals[0].name, "tb.gen_block.sig_a");
        assert_eq!(header.signals[1].name, "tb.my_task.sig_b");
        assert_eq!(header.signals[2].name, "tb.my_func.sig_c");
    }

    // ---- Regression: multi-character VCD IDs ----

    #[test]
    fn test_parse_header_multichar_ids() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 1 A1 sig_a $end
$var wire 1 !! sig_b $end
$var wire 1 n0 sig_c $end
$var wire 8 {2 data [7:0] $end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);

        assert_eq!(header.signals.len(), 4);
        assert_eq!(header.signals[0].id, "A1");
        assert_eq!(header.signals[1].id, "!!");
        assert_eq!(header.signals[2].id, "n0");
        assert_eq!(header.signals[3].id, "{2");
    }

    // ---- Regression: truncated VCD (EOF mid-token) ----

    #[test]
    fn test_truncated_vcd_eof_mid_header() {
        let vcd = "$timescale 1ns $end\n\
$scope module tb $end\n\
$var wire 1 ! clk"; // EOF mid-$var, no $end, no $enddefinitions
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);
        // Should not panic; may find 0 or 1 signals depending on parsing
        assert!(header.signals.len() <= 1);
    }

    // ---- Regression: CRLF line endings ----

    #[test]
    fn test_crlf_line_endings() {
        let vcd = "$timescale 1ns $end\r\n\
$scope module tb $end\r\n\
$var wire 1 ! clk $end\r\n\
$var wire 8 # data [7:0] $end\r\n\
$upscope $end\r\n\
$enddefinitions $end\r\n\
#0\r\n\
0!\r\n";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);
        assert_eq!(header.signals.len(), 2, "CRLF: should parse 2 signals");
        assert_eq!(header.signals[0].name, "tb.clk");
        assert_eq!(header.signals[0].id, "!");
        assert_eq!(header.signals[1].name, "tb.data[7:0]");
        assert_eq!(header.signals[1].id, "#");
        assert_eq!(&vcd[header.body_offset as usize..], "#0\r\n0!\r\n");
        assert_eq!(header.unterminated_final_line, None);
    }

    // ---- Regression: $comment in header ----

    #[test]
    fn test_comment_in_header() {
        let vcd = "\
$comment This is a test VCD file $end
$date Mon Jan 01 00:00:00 2024 $end
$version Verilator 5.0 $end
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);
        assert_eq!(header.signals.len(), 1);
        assert_eq!(header.signals[0].name, "tb.clk");
    }

    // ---- Regression: $timescale / $var spanning multiple lines ----

    #[test]
    fn test_multiline_var() {
        let vcd = "\
$timescale
    1ns
$end
$scope module tb $end
$var wire 1
    ! clk
$end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);
        assert_eq!(header.signals.len(), 1, "multi-line $var should parse");
        assert_eq!(header.signals[0].name, "tb.clk");
    }

    // ---- Regression: duplicate $var IDs (aliases) ----

    #[test]
    fn test_duplicate_var_ids_alias() {
        let vcd = "\
$timescale 1ns $end
$scope module tb $end
$var wire 8 # data_a [7:0] $end
$var wire 8 # data_b [7:0] $end
$upscope $end
$enddefinitions $end
";
        let mut reader = std::io::BufReader::new(vcd.as_bytes());
        let header = parse_header(&mut reader);
        assert_eq!(header.signals.len(), 2, "aliases should both appear");
        // Both should map to the same VCD ID
        let indices = header.id_to_indices.get("#").unwrap();
        assert_eq!(indices.len(), 2, "alias ID should map to 2 signal indices");
    }
}

#[cfg(test)]
mod exact_time_tests {
    use super::*;
    #[test]
    fn time_token_exact_timescale_normalization() {
        for (text, exponent) in [
            ("1ps", -12),
            ("10ps", -11),
            ("100ps", -10),
            ("1ns", -9),
            ("10 ns", -8),
            ("100ns", -7),
            ("1us", -6),
            ("1ms", -3),
            ("1s", 0),
            ("1fs", -15),
            ("2ns", -9),
            ("10bad", -8),
        ] {
            let source = format!("$timescale {text} $end\n$enddefinitions $end\n");
            let header = parse_header(&mut std::io::Cursor::new(source));
            assert_eq!(header.timescale_exponent, Some(exponent), "{text}");
        }
        let header = parse_header(&mut std::io::Cursor::new("$enddefinitions $end\n"));
        assert_eq!(header.timescale_exponent, Some(-9));
    }
}
