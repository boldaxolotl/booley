//! Value formatting (bin->hex) and signal tree display.

use std::collections::BTreeMap;
use std::io::{self, Write};

// -- Typed time tokens (v0.2 Phase 4) -----------------------------------------

/// A time argument with an explicit unit. Parsed from CLI strings like
/// `100c`, `100t`, `100ns`, or the bare `100` (cycles in sync mode only).
///
/// Resolution to a simulation tick or cycle number is deferred until the
/// store header is available, since `ns`/`us`/`ms`/`ps` units must
/// be converted via the VCD timescale and `c` (cycle) units need the clock
/// period.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TimeToken {
    /// Cycle count (`100`, `100c`). Bare form only allowed in sync mode.
    Cycle(i64),
    /// Raw simulation tick (`100t`).
    Tick(i64),
    /// Picoseconds (`100ps`).
    Pico(i64),
    /// Nanoseconds (`100ns`).
    Nano(i64),
    /// Microseconds (`100us`).
    Micro(i64),
    /// Milliseconds (`100ms`).
    Milli(i64),
}

impl TimeToken {
    /// Parse a time token from a CLI string.
    ///
    /// Grammar: `integer suffix?` where `suffix` ∈ `{c, t, ns, us, ms, ps}`.
    /// In **sync** mode a bare integer (no suffix) means cycles. In **async**
    /// mode bare integers are rejected — callers must spell `100c` / `100t` /
    /// `100ns` explicitly. This catches the historical footgun where a value
    /// from a sync-mode invocation was reused under `--async` and silently
    /// changed meaning from "cycle" to "tick".
    pub fn parse(s: &str, async_mode: bool) -> Result<TimeToken, String> {
        let s = s.trim();
        if s.is_empty() {
            return Err("empty time token".to_string());
        }
        let (num_str, suffix) = split_time_suffix(s);
        if num_str.is_empty() {
            return Err(format!("invalid time token: '{}'", s));
        }
        let n: i64 = num_str
            .parse()
            .map_err(|_| format!("invalid integer in time token: '{}'", s))?;
        match suffix {
            "" => {
                if async_mode {
                    Err(format!(
                        "bare integer '{}' is ambiguous in async mode — use a unit \
                         suffix ('{n}c', '{n}t', '{n}ns'); see `bwave docs show reference/time-tokens`",
                        s, n = n
                    ))
                } else {
                    Ok(TimeToken::Cycle(n))
                }
            }
            "c" => Ok(TimeToken::Cycle(n)),
            "t" => Ok(TimeToken::Tick(n)),
            "ps" => Ok(TimeToken::Pico(n)),
            "ns" => Ok(TimeToken::Nano(n)),
            "us" => Ok(TimeToken::Micro(n)),
            "ms" => Ok(TimeToken::Milli(n)),
            other => Err(format!(
                "unknown time-unit suffix '{}' in '{}' (expected c / t / ps / ns / us / ms)",
                other, s
            )),
        }
    }

    /// Resolve a physical instant to its earlier simulation tick, exactly.
    /// Cycle tokens require the caller's clock mapping.
    pub fn resolve_to_tick(&self, timescale_exponent: Option<i8>) -> Result<i64, String> {
        let (value, unit) = match *self {
            Self::Tick(n) => return Ok(n),
            Self::Cycle(_) => return Err("cycle token requires clock-aware resolution".into()),
            Self::Pico(n) => (n, -12),
            Self::Nano(n) => (n, -9),
            Self::Micro(n) => (n, -6),
            Self::Milli(n) => (n, -3),
        };
        let exponent = timescale_exponent.ok_or("no VCD timescale available")?;
        i64::try_from(scale_time(value as i128, unit, exponent)?)
            .map_err(|_| "resolved time exceeds signed tick bounds".into())
    }
}

/// Scale an integer physical value to ticks, flooring fractional ticks.
/// Bounded powers cover the entire i8 timescale range without float rounding.
fn scale_time(value: i128, unit: i8, exponent: i8) -> Result<i128, String> {
    if value == 0 {
        return Ok(0);
    }
    let delta = i16::from(unit) - i16::from(exponent);
    if delta >= 0 {
        let factor = 10_i128
            .checked_pow(delta as u32)
            .ok_or("resolved time exceeds tick bounds")?;
        value
            .checked_mul(factor)
            .ok_or_else(|| "resolved time exceeds tick bounds".into())
    } else {
        match 10_i128.checked_pow((-delta) as u32) {
            Some(divisor) => Ok(value.div_euclid(divisor)),
            None => Ok(if value < 0 { -1 } else { 0 }),
        }
    }
}

/// Render `ticks` as exact nanoseconds in the store's timescale (`6.4ns`,
/// `10ns`), or `<ticks> ticks` when the store has no timescale exponent.
/// Decimal digit shifting, not `f64`, so no timescale loses or invents digits.
pub(crate) fn format_tick_time(ticks: u64, exponent: Option<i8>) -> String {
    let Some(exponent) = exponent else {
        return format!("{ticks} ticks");
    };
    let shift = i32::from(exponent) + 9;
    if ticks == 0 || shift >= 0 {
        let zeros = if ticks == 0 { 0 } else { shift as usize };
        return format!("{ticks}{}ns", "0".repeat(zeros));
    }
    let places = shift.unsigned_abs() as usize;
    let digits = format!("{ticks:0>width$}", width = places + 1);
    let (whole, fraction) = digits.split_at(digits.len() - places);
    match fraction.trim_end_matches('0') {
        "" => format!("{whole}ns"),
        fraction => format!("{whole}.{fraction}ns"),
    }
}

/// Convert legacy nonnegative integer nanoseconds using unsigned tick bounds.
/// Missing metadata preserves the legacy raw-tick fallback.
pub(crate) fn nanoseconds_to_tick(value: u64, exponent: Option<i8>) -> Result<u64, String> {
    let Some(exponent) = exponent else {
        return Ok(value);
    };
    u64::try_from(scale_time(value as i128, -9, exponent)?)
        .map_err(|_| "resolved time exceeds unsigned tick bounds".into())
}

/// Split a time-token string into (numeric_prefix, unit_suffix).
/// `"100ns"` → `("100", "ns")`, `"100"` → `("100", "")`, `"-5c"` → `("-5", "c")`.
fn split_time_suffix(s: &str) -> (&str, &str) {
    // Walk from the end: the suffix is the longest run of ASCII letters.
    let mut split_at = s.len();
    for (i, ch) in s.char_indices().rev() {
        if ch.is_ascii_alphabetic() {
            split_at = i;
        } else {
            break;
        }
    }
    (&s[..split_at], &s[split_at..])
}

/// Parse a time-range string `START:END` into a pair of tokens. Either side
/// may be empty (open-ended), and the colon itself may be omitted for a
/// single-point form (then `START == END`).
pub fn parse_time_range(
    s: &str,
    async_mode: bool,
) -> Result<(Option<TimeToken>, Option<TimeToken>), String> {
    let parts: Vec<&str> = s.splitn(2, ':').collect();
    if parts.len() == 1 {
        let t = TimeToken::parse(parts[0], async_mode)?;
        return Ok((Some(t), Some(t)));
    }
    let start = if parts[0].is_empty() {
        None
    } else {
        Some(TimeToken::parse(parts[0], async_mode)?)
    };
    let end = if parts[1].is_empty() {
        None
    } else {
        Some(TimeToken::parse(parts[1], async_mode)?)
    };
    Ok((start, end))
}

/// The `-t` error for a range whose start lies after its end.
pub fn reversed_range_message(text: &str, start: i64, end: i64) -> String {
    format!("-t '{text}': start ({start}) is after end ({end}) — did you mean `{end}:{start}`?")
}

// -- Radix display control ----------------------------------------------------

/// Display radix for signal values.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Radix {
    Hex,
    Dec,
    Bin,
}

/// Split a radix suffix from a signal pattern: "coeff%d" → ("coeff", Dec).
/// No suffix or `%h` → Hex.
///
/// An unknown suffix (`coeff%u`) is an error, not a fallback: `%` cannot
/// appear in a Verilog identifier, so the pattern would keep the suffix,
/// match nothing, and be dropped from the result set without a word — a
/// `wave` with nine `-s` filters silently rendered two rows because seven
/// carried `%u`. Fail loudly instead.
pub fn parse_radix_suffix(s: &str) -> Result<(String, Radix), String> {
    if let Some(base) = s.strip_suffix("%d") {
        Ok((base.to_string(), Radix::Dec))
    } else if let Some(base) = s.strip_suffix("%b") {
        Ok((base.to_string(), Radix::Bin))
    } else if let Some(base) = s.strip_suffix("%h") {
        Ok((base.to_string(), Radix::Hex))
    } else if let Some(pct) = s.rfind('%') {
        Err(format!(
            "unknown radix suffix '{}' in pattern '{}' — valid radixes are \
             %h (hex, default), %d (decimal), %b (binary)",
            &s[pct..],
            s
        ))
    } else {
        Ok((s.to_string(), Radix::Hex))
    }
}

/// Parse a Verilog-style literal: "'d255" → "FF", "'b11111111" → "FF", "'hFF" → "FF".
/// Optional decimal width prefix: "8'd255" also accepted.
/// Also accepts a bare decimal integer: "0", "1", "255" → "0", "1", "FF".
/// Bare hex-looking strings (e.g. "FF", "C1C") are rejected with a hint.
/// Digits per base: hex `0-9 a-f x z`, binary `0 1 x z`, decimal `0-9` or a
/// single `x`/`z`. `_` may follow the first digit and is ignored. Any other
/// character is an error naming the literal as typed.
/// Returns the literal as typed, its normalized uppercase hex (X/Z kept as
/// `X`/`Z`) and its width prefix.
pub fn parse_verilog_literal(s: &str) -> Result<VerilogLiteral, String> {
    let hex = parse_literal_hex(s)?;
    let width = s
        .find('\'')
        .and_then(|tick_pos| s[..tick_pos].parse::<u32>().ok());
    Ok(VerilogLiteral {
        text: s.to_string(),
        hex,
        width,
    })
}

/// A parsed Verilog value literal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct VerilogLiteral {
    /// The literal as the user typed it.
    pub text: String,
    /// Normalized uppercase hex (X/Z kept as `X`/`Z`).
    pub hex: String,
    /// The width prefix; `None` when absent or not a `u32`.
    pub width: Option<u32>,
}

fn plural_bits(n: u32) -> String {
    format!("{n} bit{}", if n == 1 { "" } else { "s" })
}

impl VerilogLiteral {
    /// Bits the value needs, without leading zeros (0 needs none). `None`
    /// when the literal has X or Z digits.
    pub fn bits(&self) -> Option<u32> {
        if contains_xz(&self.hex) {
            return None;
        }
        let digits = self.hex.trim_start_matches('0');
        let Some(first) = digits.bytes().next() else {
            return Some(0);
        };
        let top = (first as char).to_digit(16)?;
        let rest = u32::try_from(digits.len() - 1).unwrap_or(u32::MAX);
        Some(
            rest.saturating_mul(4)
                .saturating_add(32 - top.leading_zeros()),
        )
    }

    /// Bits and width when the value needs more bits than its own width prefix.
    pub fn overflow(&self) -> Option<(u32, u32)> {
        let (bits, width) = (self.bits()?, self.width?);
        (bits > width).then_some((bits, width))
    }

    /// `needs <n> bits, more than its <w>-bit width` when the value overflows
    /// its width prefix.
    pub fn overflow_clause(&self) -> Option<String> {
        let (bits, width) = self.overflow()?;
        Some(format!(
            "needs {}, more than its {width}-bit width",
            plural_bits(bits)
        ))
    }

    /// `needs <n> bits` clause, with the width-prefix overflow when present.
    pub fn needs_clause(&self) -> Option<String> {
        self.overflow_clause().or_else(|| {
            self.bits()
                .map(|bits| format!("needs {}", plural_bits(bits)))
        })
    }

    /// `needs ...` clause followed by `and <tail>`.
    pub fn needs_and(&self, tail: &str) -> Option<String> {
        let joiner = if self.overflow().is_some() {
            ", and"
        } else {
            " and"
        };
        Some(format!("{}{joiner} {tail}", self.needs_clause()?))
    }

    /// Warning for an event literal: it overflows its width prefix, or never
    /// matches the `too_narrow` signals (name, width).
    pub fn fit_warning(&self, too_narrow: &[(&str, u32)]) -> Option<String> {
        if too_narrow.is_empty() {
            let clause = self.overflow_clause()?;
            return Some(format!(
                "{} {clause}; it is compared untruncated",
                self.text
            ));
        }
        let names: Vec<String> = too_narrow
            .iter()
            .map(|(name, width)| format!("{name} ({width}-bit)"))
            .collect();
        let tail = format!("never matches {}", names.join(", "));
        Some(format!("{} {}", self.text, self.needs_and(&tail)?))
    }
}

fn parse_literal_hex(s: &str) -> Result<String, String> {
    let Some(tick_pos) = s.find('\'') else {
        // No tick: accept bare decimal integer (digits only).
        if s.as_bytes().first().is_some_and(u8::is_ascii_digit) {
            if let Ok(digits) = literal_digits(s, s) {
                if digits.bytes().all(|b| b.is_ascii_digit()) {
                    return Ok(decimal_to_hex(&digits));
                }
            }
        }
        return Err(format!(
            "bare value '{}' is decimal-only; use 'hXX for hex, 'bNN for binary, or 'dNNN for decimal",
            s
        ));
    };
    let invalid = |reason: String| format!("invalid Verilog literal '{s}': {reason}");

    let width_prefix = &s[..tick_pos];
    if !width_prefix.bytes().all(|b| b.is_ascii_digit()) {
        return Err(invalid("invalid width prefix".into()));
    }
    let mut after_tick = s[tick_pos + 1..].chars();
    let Some(radix) = after_tick.next() else {
        return Err(invalid("missing radix character after '".into()));
    };
    let digits = literal_digits(s, after_tick.as_str())?;
    match radix {
        'd' | 'D' => decimal_digits_to_hex(&digits).map_err(invalid),
        'h' | 'H' => match digits.bytes().find(|b| !is_hex_or_xz(*b)) {
            Some(b) => Err(invalid(format!("'{}' is not a hex digit", b as char))),
            None => Ok(digits.to_uppercase()),
        },
        'b' | 'B' => binary_digits_to_hex(&digits).map_err(invalid),
        _ => Err(invalid(format!(
            "invalid radix '{radix}' (use 'd, 'h or 'b)"
        ))),
    }
}

fn is_hex_or_xz(b: u8) -> bool {
    b.is_ascii_hexdigit() || matches!(b, b'x' | b'X' | b'z' | b'Z')
}

/// Digits of a literal with `_` removed. Errors when there are none or when
/// `_` comes first. `literal` is the whole literal, for the message.
fn literal_digits(literal: &str, raw: &str) -> Result<String, String> {
    if raw.is_empty() {
        return Err(format!(
            "invalid Verilog literal '{literal}': missing digits"
        ));
    }
    if raw.starts_with('_') {
        return Err(format!(
            "invalid Verilog literal '{literal}': '_' cannot come first"
        ));
    }
    Ok(raw.replace('_', ""))
}

/// Decimal digits (`0-9`), or exactly one `x`/`z`, as normalized hex.
fn decimal_digits_to_hex(digits: &str) -> Result<String, String> {
    if digits.eq_ignore_ascii_case("x") || digits.eq_ignore_ascii_case("z") {
        return Ok(digits.to_uppercase());
    }
    if digits.bytes().all(|b| b.is_ascii_digit()) {
        return Ok(decimal_to_hex(digits));
    }
    Err("decimal digits are 0-9 or a single x or z".into())
}

/// Binary digits (`0 1 x z`) as normalized hex. A value with X/Z digits is
/// reduced like a stored value (`minimal_xz`), so `8'b0000001x` is `1X`.
fn binary_digits_to_hex(digits: &str) -> Result<String, String> {
    if let Some(b) = digits
        .bytes()
        .find(|b| !matches!(b, b'0' | b'1' | b'x' | b'X' | b'z' | b'Z'))
    {
        return Err(format!("'{}' is not a binary digit", b as char));
    }
    match bin_to_hex(digits) {
        Some(hex) => Ok(hex),
        None => Ok(crate::cache::minimal_xz(digits.to_lowercase()).to_uppercase()),
    }
}

/// Format a hex value in the given radix for display.
/// `hex_val` is the internal uppercase-hex representation (may contain x/z).
pub fn format_value_with_radix(hex_val: &str, _width: u32, radix: Radix) -> String {
    match radix {
        Radix::Hex => hex_val.to_string(),
        Radix::Dec => {
            if hex_val
                .bytes()
                .any(|b| b == b'x' || b == b'X' || b == b'z' || b == b'Z')
            {
                return hex_val.to_string();
            }
            hex_to_decimal(hex_val)
        }
        Radix::Bin => {
            if hex_val
                .bytes()
                .any(|b| b == b'x' || b == b'X' || b == b'z' || b == b'Z')
            {
                return hex_val.to_string();
            }
            hex_to_binary(hex_val)
        }
    }
}

/// Format an internal hex value as a Verilog literal with radix prefix.
/// E.g. hex "FF" → "'hFF", or with Dec radix → "'d255".
pub fn format_as_verilog_literal(hex_val: &str, _width: u32, radix: Radix) -> String {
    if hex_val
        .bytes()
        .any(|b| b == b'x' || b == b'X' || b == b'z' || b == b'Z')
    {
        return format!("'h{}", hex_val);
    }
    match radix {
        Radix::Hex => format!("'h{}", hex_val),
        Radix::Dec => format!("'d{}", hex_to_decimal(hex_val)),
        Radix::Bin => format!("'b{}", hex_to_binary(hex_val)),
    }
}

/// Convert uppercase hex string to decimal string (big-integer, no crate needed).
fn hex_to_decimal(hex: &str) -> String {
    let hex = hex.trim_start_matches('0');
    if hex.is_empty() {
        return "0".to_string();
    }
    // Build a big-integer as a Vec<u8> of decimal digits (LSB first).
    let mut digits: Vec<u8> = vec![0];
    for &b in hex.as_bytes() {
        let nibble = HEX_DECODE_NIBBLE[b as usize];
        if nibble > 0x0F {
            return hex.to_string(); // not valid hex, return as-is
        }
        // digits = digits * 16 + nibble
        let mut carry = nibble as u16;
        for d in digits.iter_mut() {
            let v = (*d as u16) * 16 + carry;
            *d = (v % 10) as u8;
            carry = v / 10;
        }
        while carry > 0 {
            digits.push((carry % 10) as u8);
            carry /= 10;
        }
    }
    digits.iter().rev().map(|d| (b'0' + d) as char).collect()
}

/// Convert a decimal string to uppercase hex (big-integer).
fn decimal_to_hex(dec: &str) -> String {
    let dec = dec.trim_start_matches('0');
    if dec.is_empty() {
        return "0".to_string();
    }
    // Build big-integer as Vec<u8> of hex nibbles (LSB first).
    let mut nibbles: Vec<u8> = vec![0];
    for &b in dec.as_bytes() {
        let digit = b - b'0';
        // nibbles = nibbles * 10 + digit
        let mut carry = digit as u16;
        for n in nibbles.iter_mut() {
            let v = (*n as u16) * 10 + carry;
            *n = (v % 16) as u8;
            carry = v / 16;
        }
        while carry > 0 {
            nibbles.push((carry % 16) as u8);
            carry /= 16;
        }
    }
    nibbles
        .iter()
        .rev()
        .map(|n| HEX_NIBBLE[*n as usize] as char)
        .collect()
}

/// Convert hex string to binary string (no leading zeros except for "0").
fn hex_to_binary(hex: &str) -> String {
    let hex = hex.trim_start_matches('0');
    if hex.is_empty() {
        return "0".to_string();
    }
    let mut result = String::with_capacity(hex.len() * 4);
    let mut first = true;
    for &b in hex.as_bytes() {
        let nibble = HEX_DECODE_NIBBLE[b as usize];
        if nibble > 0x0F {
            return hex.to_string();
        }
        if first {
            // Skip leading zeros in the first nibble
            let bits = format!("{:b}", nibble);
            result.push_str(&bits);
            first = false;
        } else {
            let bits = format!("{:04b}", nibble);
            result.push_str(&bits);
        }
    }
    if result.is_empty() {
        "0".to_string()
    } else {
        result
    }
}

/// Format a VCD value as hex (multi-bit) or raw (1-bit / x/z).
///
/// Input values (after stripping VCD prefixes):
///   - single char: '0', '1', 'x', 'z'
///   - raw binary string: "0110..." (no 'b' prefix)
///   - real number string: "1.5" (no 'r' prefix)
pub fn format_value(val: &str) -> String {
    if val.len() <= 1 {
        return val.to_string();
    }

    // Check for x/z in multi-bit -- show as-is (binary with unknowns)
    if val.contains('x') || val.contains('z') || val.contains('X') || val.contains('Z') {
        return val.to_string();
    }

    // Try binary-to-hex conversion using nibble-based approach
    bin_to_hex(val).unwrap_or_else(|| val.to_string())
}

const HEX_NIBBLE: [u8; 16] = *b"0123456789ABCDEF";

/// Fast nibble-based binary-to-uppercase-hex conversion.
/// Returns None if input is not a valid binary string.
fn bin_to_hex(bin: &str) -> Option<String> {
    if bin.is_empty() {
        return Some("0".to_string());
    }

    // Validate all chars are 0 or 1
    if !bin.bytes().all(|b| b == b'0' || b == b'1') {
        return None;
    }

    // Pad to multiple of 4 by processing leading partial nibble
    let mut hex = String::with_capacity((bin.len() + 3) / 4);
    let remainder = bin.len() % 4;
    let start = if remainder > 0 {
        let nibble = u8_from_bin(&bin[..remainder]);
        if nibble > 0 || bin.len() <= 4 {
            hex.push(nibble_to_hex(nibble));
        }
        remainder
    } else {
        0
    };

    // Process full nibbles
    let mut i = start;
    let skip_leading = hex.is_empty();
    while i + 4 <= bin.len() {
        let nibble = u8_from_bin(&bin[i..i + 4]);
        if !skip_leading || nibble > 0 || !hex.is_empty() || i + 4 >= bin.len() {
            hex.push(nibble_to_hex(nibble));
        }
        i += 4;
    }

    if hex.is_empty() {
        Some("0".to_string())
    } else {
        Some(hex)
    }
}

fn u8_from_bin(s: &str) -> u8 {
    let mut val = 0u8;
    for b in s.bytes() {
        val = (val << 1) | (b - b'0');
    }
    val
}

fn nibble_to_hex(n: u8) -> char {
    match n {
        0..=9 => (b'0' + n) as char,
        10..=15 => (b'A' + n - 10) as char,
        _ => unreachable!(),
    }
}

// -- Binary packing for .bwave v4 ----------------------------------------

/// Hex ASCII → nibble value. Values > 0x0F indicate invalid (non-hex) input.
const HEX_DECODE_NIBBLE: [u8; 256] = {
    let mut t = [0xFFu8; 256];
    t[b'0' as usize] = 0;
    t[b'1' as usize] = 1;
    t[b'2' as usize] = 2;
    t[b'3' as usize] = 3;
    t[b'4' as usize] = 4;
    t[b'5' as usize] = 5;
    t[b'6' as usize] = 6;
    t[b'7' as usize] = 7;
    t[b'8' as usize] = 8;
    t[b'9' as usize] = 9;
    t[b'A' as usize] = 10;
    t[b'B' as usize] = 11;
    t[b'C' as usize] = 12;
    t[b'D' as usize] = 13;
    t[b'E' as usize] = 14;
    t[b'F' as usize] = 15;
    t[b'a' as usize] = 10;
    t[b'b' as usize] = 11;
    t[b'c' as usize] = 12;
    t[b'd' as usize] = 13;
    t[b'e' as usize] = 14;
    t[b'f' as usize] = 15;
    t
};

/// Convert hex string to u128. Returns None if value contains x/z or exceeds 128 bits.
pub fn hex_to_u128(hex: &str) -> Option<u128> {
    let hex = hex.trim_start_matches('0');
    if hex.is_empty() {
        return Some(0);
    }
    if hex.len() > 32 {
        return None;
    }
    if hex
        .bytes()
        .any(|b| b == b'x' || b == b'X' || b == b'z' || b == b'Z')
    {
        return None;
    }
    u128::from_str_radix(hex, 16).ok()
}

/// Extract bits [msb:lsb] from a u128 value (Verilog convention).
pub fn slice_bits(val: u128, msb: u32, lsb: u32) -> u128 {
    let width = msb - lsb + 1;
    if width >= 128 {
        return val;
    }
    if lsb >= 128 {
        return 0;
    }
    let mask = (1u128 << width) - 1;
    (val >> lsb) & mask
}

/// Slice bits [msb:lsb] of a stored signal value, preserving X/Z bits that fall
/// inside the requested range. The input may be:
///   - pure hex (uppercase or lowercase) — each char = 4 bits.
///   - VCD-style binary with x/z (each char = 1 bit) — when X/Z is present and
///     the string is of length ≤ sig_width, this form is auto-detected.
///   - hex with nibble-level X/Z (e.g. "XX0C1C") — accepted as fallback.
///
/// Output is hex packed to ceil(slice_width/4) nibbles; a nibble that contains
/// any X bit becomes 'X', any Z bit becomes 'Z'. The output flows through
/// `values_match` for equality comparison, which is tolerant of leading zeros
/// and case.
pub fn hex_slice(value: &str, sig_width: u32, msb: u32, lsb: u32) -> String {
    if msb < lsb || msb >= sig_width {
        return "0".to_string();
    }
    let bits = expand_to_bits(value, sig_width);
    if bits.is_empty() {
        return value.to_string();
    }
    let high = (sig_width - 1 - msb) as usize;
    let low = (sig_width - 1 - lsb) as usize;
    pack_bits_to_hex(&bits[high..=low])
}

/// Full-width bits of a stored value, MSB first in `0`/`1`/`x`/`z`. A short
/// x/z bit-text value is left-extended with its leading x/z (zero otherwise)
/// before expanding: the store drops that padding (`cache::minimal_xz`), and
/// `expand_to_bits` alone would read it as 0. `None` for text that is not a
/// vector value (a real's `1.5`).
pub fn value_bits(value: &str, width: u32) -> Option<String> {
    let bit_text = |b: u8| matches!(b.to_ascii_lowercase(), b'0' | b'1' | b'x' | b'z');
    let short = value.len() < width as usize
        && value.bytes().all(bit_text)
        && value.bytes().any(|b| !matches!(b, b'0' | b'1'));
    let extended;
    let value = if short {
        let fill = match value.as_bytes()[0].to_ascii_lowercase() {
            c @ (b'x' | b'z') => c as char,
            _ => '0',
        };
        extended = fill.to_string().repeat(width as usize - value.len()) + value;
        extended.as_str()
    } else {
        value
    };
    let bits = expand_to_bits(value, width);
    (!bits.is_empty()).then(|| String::from_utf8_lossy(&bits).into_owned())
}

/// Bits `msb..=lsb` (offsets from the least significant bit) of a stored
/// value, in the store's canonical form (see `value_bits`).
pub fn slice_value(value: &str, width: u32, msb: u32, lsb: u32) -> String {
    let Some(bits) = value_bits(value, width) else {
        return value.to_string();
    };
    let (high, low) = ((width - 1 - msb) as usize, (width - 1 - lsb) as usize);
    crate::cache::minimal_xz(format_value(&bits[high..=low]))
}

fn expand_to_bits(value: &str, sig_width: u32) -> Vec<u8> {
    let width = sig_width as usize;
    if width == 0 {
        return Vec::new();
    }
    let has_xz = value
        .bytes()
        .any(|b| matches!(b, b'x' | b'X' | b'z' | b'Z'));
    // Detect binary form: every char is 0/1/x/z and total length ≤ sig_width.
    // Pure-binary clean values (no x/z) are stored as hex in this codebase, so
    // the binary branch only triggers when x/z forces VCD raw form.
    let is_binary = has_xz
        && value.len() <= width
        && value
            .bytes()
            .all(|b| matches!(b, b'0' | b'1' | b'x' | b'X' | b'z' | b'Z'));

    let mut bits: Vec<u8> = Vec::with_capacity(width);
    if is_binary {
        let pad = width.saturating_sub(value.len());
        for _ in 0..pad {
            bits.push(b'0');
        }
        for b in value.bytes() {
            bits.push(b.to_ascii_lowercase());
        }
    } else {
        // Hex form (potentially with nibble-level X/Z).
        let total_bits = value.len().saturating_mul(4);
        let pad_bits = width.saturating_sub(total_bits);
        for _ in 0..pad_bits {
            bits.push(b'0');
        }
        let skip_bits = total_bits.saturating_sub(width);
        let mut idx = 0usize;
        for b in value.bytes() {
            let nibble: [u8; 4] = match b {
                b'x' | b'X' => [b'x'; 4],
                b'z' | b'Z' => [b'z'; 4],
                _ => {
                    let v = match (b as char).to_digit(16) {
                        Some(n) => n as u8,
                        None => return Vec::new(), // invalid input → caller falls back
                    };
                    [
                        if v & 0x8 != 0 { b'1' } else { b'0' },
                        if v & 0x4 != 0 { b'1' } else { b'0' },
                        if v & 0x2 != 0 { b'1' } else { b'0' },
                        if v & 0x1 != 0 { b'1' } else { b'0' },
                    ]
                }
            };
            for &nb in &nibble {
                if idx >= skip_bits {
                    bits.push(nb);
                }
                idx += 1;
            }
        }
    }
    // Defensive: pad MSB with 0 if input was shorter than declared width.
    while bits.len() < width {
        bits.insert(0, b'0');
    }
    bits.truncate(width);
    bits
}

fn pack_bits_to_hex(bits: &[u8]) -> String {
    if bits.is_empty() {
        return "0".to_string();
    }
    let pad = (4 - bits.len() % 4) % 4;
    let mut padded: Vec<u8> = Vec::with_capacity(pad + bits.len());
    for _ in 0..pad {
        padded.push(b'0');
    }
    padded.extend_from_slice(bits);
    let mut out = String::with_capacity(padded.len() / 4);
    for chunk in padded.chunks(4) {
        let any_x = chunk.iter().any(|&b| b == b'x');
        let any_z = chunk.iter().any(|&b| b == b'z');
        let c = if any_x {
            'X'
        } else if any_z {
            'Z'
        } else {
            let mut v = 0u8;
            for &b in chunk {
                v = (v << 1) | (b - b'0');
            }
            if v < 10 {
                (b'0' + v) as char
            } else {
                (b'A' + v - 10) as char
            }
        };
        out.push(c);
    }
    out
}

/// Compare two hex strings for numeric equality: strip leading zeros, case-fold.
/// Works for arbitrarily wide values (no integer parsing).
fn canonical_hex_eq(a: &str, b: &str) -> bool {
    let a = a.trim_start_matches('0');
    let b = b.trim_start_matches('0');
    a.eq_ignore_ascii_case(b)
}

/// Tree node for hierarchical signal display.
enum TreeNode {
    Module(BTreeMap<String, TreeNode>),
    Signal { width: u32, var_type: String },
}

/// Print signals grouped by module hierarchy with metadata.
/// Matches Python's _print_signal_tree output format.
pub fn print_signal_tree(
    signals: &[(String, u32, String)],
    out: &mut impl Write,
) -> io::Result<()> {
    // Build tree from dotted names
    let mut root: BTreeMap<String, TreeNode> = BTreeMap::new();
    for (name, width, vtype) in signals {
        let parts: Vec<&str> = name.split('.').collect();
        insert_into_tree(&mut root, &parts, *width, vtype.clone());
    }
    print_tree_node(&root, 0, out)
}

/// Print only the scope (module) hierarchy from a list of signals, with the
/// per-module signal count. Leaf signal names are suppressed. Used by --tree.
pub fn print_scope_tree(signals: &[(String, u32, String)], out: &mut impl Write) -> io::Result<()> {
    let mut root: BTreeMap<String, TreeNode> = BTreeMap::new();
    for (name, width, vtype) in signals {
        let parts: Vec<&str> = name.split('.').collect();
        insert_into_tree(&mut root, &parts, *width, vtype.clone());
    }
    print_scope_node(&root, 0, out)
}

fn print_scope_node(
    node: &BTreeMap<String, TreeNode>,
    indent: usize,
    out: &mut impl Write,
) -> io::Result<()> {
    let prefix = "  ".repeat(indent);
    for (key, val) in node {
        if key.starts_with('\x00') {
            continue;
        }
        if let TreeNode::Module(children) = val {
            let sig_count = count_signals(children);
            writeln!(out, "{}{:<30} ({} signals)", prefix, key, sig_count)?;
            print_scope_node(children, indent + 1, out)?;
        }
    }
    Ok(())
}

fn insert_into_tree(
    node: &mut BTreeMap<String, TreeNode>,
    parts: &[&str],
    width: u32,
    var_type: String,
) {
    if parts.len() == 1 {
        // Leaf signal -- use \x00 prefix to sort after modules (matching Python)
        node.insert(
            format!("\x00{}", parts[0]),
            TreeNode::Signal { width, var_type },
        );
    } else {
        let entry = node
            .entry(parts[0].to_string())
            .or_insert_with(|| TreeNode::Module(BTreeMap::new()));
        if let TreeNode::Module(ref mut children) = entry {
            insert_into_tree(children, &parts[1..], width, var_type);
        }
    }
}

fn count_signals(node: &BTreeMap<String, TreeNode>) -> usize {
    let mut count = 0;
    for (key, val) in node {
        match val {
            TreeNode::Signal { .. } if key.starts_with('\x00') => count += 1,
            TreeNode::Module(children) => count += count_signals(children),
            _ => {}
        }
    }
    count
}

fn print_tree_node(
    node: &BTreeMap<String, TreeNode>,
    indent: usize,
    out: &mut impl Write,
) -> io::Result<()> {
    let prefix = "  ".repeat(indent);

    // Modules first (alphabetical -- BTreeMap guarantees this)
    for (key, val) in node {
        if key.starts_with('\x00') {
            continue;
        }
        if let TreeNode::Module(children) = val {
            let sig_count = count_signals(children);
            writeln!(out, "{}{:<30} ({} signals)", prefix, key, sig_count)?;
            print_tree_node(children, indent + 1, out)?;
        }
    }

    // Leaf signals (alphabetical by name without \x00 prefix)
    for (key, val) in node {
        if !key.starts_with('\x00') {
            continue;
        }
        if let TreeNode::Signal { width, var_type } = val {
            let sig_name = &key[1..]; // strip \x00 prefix
            let width_str = format!("{}-bit", width);
            writeln!(
                out,
                "{}{:<30} {:<8} {}",
                prefix, sig_name, var_type, width_str
            )?;
        }
    }
    Ok(())
}

/// Shared classification for all waveform trigger queries.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum TriggerMode {
    #[default]
    Literal,
    Rising,
    Falling,
    Change,
}

impl TriggerMode {
    pub fn classify(value: &str) -> Self {
        if value.eq_ignore_ascii_case("rising") {
            Self::Rising
        } else if value.eq_ignore_ascii_case("falling") {
            Self::Falling
        } else if value.eq_ignore_ascii_case("change") {
            Self::Change
        } else {
            Self::Literal
        }
    }

    pub fn directional(self) -> bool {
        matches!(self, Self::Rising | Self::Falling)
    }

    pub fn matches(self, previous: Option<&str>, current: &str, width: u32, literal: &str) -> bool {
        match self {
            Self::Literal => values_match(current, literal),
            Self::Change => previous.is_some_and(|prev| prev != current),
            Self::Rising => width == 1 && previous == Some("0") && current == "1",
            Self::Falling => width == 1 && previous == Some("1") && current == "0",
        }
    }
}

/// Compare two values for equality (safe for x/z).
/// Handles case-insensitive hex, leading zeros and x/z containment. Both sides
/// are hex strings; a target is never read as binary.
fn contains_xz(s: &str) -> bool {
    s.bytes()
        .any(|b| b == b'x' || b == b'X' || b == b'z' || b == b'Z')
}

pub fn values_match(actual: &str, target: &str) -> bool {
    if actual.eq_ignore_ascii_case(target) {
        return true;
    }

    // x/z containment matching (no allocation)
    if target.eq_ignore_ascii_case("Z") {
        return contains_xz(actual) && actual.bytes().any(|b| b == b'z' || b == b'Z');
    }
    if target.eq_ignore_ascii_case("X") {
        return contains_xz(actual) && actual.bytes().any(|b| b == b'x' || b == b'X');
    }

    if contains_xz(actual) || contains_xz(target) {
        return false;
    }

    // String-based canonical comparison — safe for arbitrarily wide values.
    // Never parse into fixed-width integers (u64 silently truncates >64-bit signals).

    // Both sides as hex: strip leading zeros, case-fold
    canonical_hex_eq(actual, target)
}

#[cfg(test)]
mod tests {
    #[test]
    fn issue_4698_slice_above_bit_127_of_a_small_value_is_zero() {
        assert_eq!(super::slice_bits(0, 255, 248), 0);
    }

    #[test]
    fn issue_1100_trigger_classification_and_observation() {
        use super::TriggerMode;
        for (keyword, mode) in [
            ("ChAnGe", TriggerMode::Change),
            ("RISING", TriggerMode::Rising),
            ("FaLlInG", TriggerMode::Falling),
        ] {
            assert_eq!(TriggerMode::classify(keyword), mode);
        }
        for literal in ["10", "'h10", "'d16", "'b10000", "x", "CHANGE "] {
            assert_eq!(TriggerMode::classify(literal), TriggerMode::Literal);
        }
        assert!(!TriggerMode::Change.matches(None, "0", 1, ""));
        assert!(TriggerMode::Change.matches(Some("x"), "0", 4, ""));
        assert!(TriggerMode::Change.matches(Some("x"), "z", 4, ""));
        assert!(!TriggerMode::Change.matches(Some("0"), "0", 4, ""));
        assert!(!TriggerMode::Rising.matches(Some("0"), "1", 4, ""));
        assert!(TriggerMode::Rising.matches(Some("0"), "1", 1, ""));
        assert!(TriggerMode::Literal.matches(None, "A", 8, "a"));
    }

    use super::*;
    use proptest::prelude::*;

    // ---- Existing unit tests ----

    #[test]
    fn test_format_value_single_bit() {
        assert_eq!(format_value("0"), "0");
        assert_eq!(format_value("1"), "1");
        assert_eq!(format_value("x"), "x");
        assert_eq!(format_value("z"), "z");
    }

    #[test]
    fn test_format_value_binary_to_hex() {
        assert_eq!(format_value("00001010"), "A");
        assert_eq!(format_value("11111111"), "FF");
        assert_eq!(format_value("00000000"), "0");
        assert_eq!(format_value("0000000000000000"), "0");
    }

    #[test]
    fn test_format_value_xz_preserved() {
        assert_eq!(format_value("0000xxxx"), "0000xxxx");
        assert_eq!(format_value("xxxxxxxx"), "xxxxxxxx");
        assert_eq!(format_value("0000zzzz"), "0000zzzz");
    }

    #[test]
    fn test_format_value_real() {
        assert_eq!(format_value("1.5"), "1.5");
    }

    #[test]
    fn literal_bits_width_and_fit_warning() {
        let lit = |s: &str| parse_verilog_literal(s).unwrap();
        assert_eq!(lit("8'd300").bits(), Some(9));
        assert_eq!(lit("'h1FF").width, None);
        assert_eq!(lit("8'd300").width, Some(8));
        assert_eq!(lit("'d0").bits(), Some(0));
        assert_eq!(lit("'h0C1C").bits(), Some(12));
        assert_eq!(lit("'h1").bits(), Some(1));
        assert_eq!(lit("'hx").bits(), None);
        assert_eq!(lit("'hx").fit_warning(&[("a", 1)]), None);
        assert_eq!(lit("8'd1").fit_warning(&[]), None);
        assert_eq!(lit("0'd1").overflow(), Some((1, 0)));
        assert_eq!(
            lit("0'd1").fit_warning(&[]).unwrap(),
            "0'd1 needs 1 bit, more than its 0-bit width; it is compared untruncated"
        );
        assert_eq!(
            lit("8'd300").fit_warning(&[("a", 8), ("b", 1)]).unwrap(),
            "8'd300 needs 9 bits, more than its 8-bit width, and never matches a (8-bit), b (1-bit)"
        );
        assert_eq!(
            lit("'h1FF").fit_warning(&[("a", 8)]).unwrap(),
            "'h1FF needs 9 bits and never matches a (8-bit)"
        );
    }

    #[test]
    fn test_values_match() {
        assert!(values_match("FF", "ff"));
        assert!(values_match("0A", "A"));
        assert!(!values_match("xxxx", "A"));
        assert!(values_match("X", "X"));
        assert!(!values_match("2", "10"));
        assert!(values_match("10", "010"));
        assert!(values_match("ff", "FF"));
        assert!(values_match("aB", "ab"));
        assert!(values_match("0a", "0A"));
        assert!(values_match("x", "X"));
        assert!(values_match("0000zzzz", "Z"));
        assert!(!values_match("0", "X"));
        assert!(!values_match("FF", "Z"));
    }

    #[test]
    fn test_bin_to_hex_edge_cases() {
        assert_eq!(bin_to_hex(""), Some("0".to_string()));
        assert_eq!(bin_to_hex("0"), Some("0".to_string()));
        assert_eq!(bin_to_hex("1"), Some("1".to_string()));
        assert_eq!(bin_to_hex("10"), Some("2".to_string()));
        assert_eq!(bin_to_hex("abc"), None);
    }

    // ---- Regression: values_match with 256-bit values (u64 overflow bug) ----

    #[test]
    fn test_values_match_256bit_hex() {
        // 256-bit value: exceeds u64 range. Old code silently truncated.
        let hex256 = "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF";
        assert!(values_match(hex256, hex256), "256-bit hex self-match");
        // Leading zeros
        let hex256_padded = format!("0000{}", hex256);
        assert!(
            values_match(&hex256_padded, hex256),
            "256-bit with leading zeros should match"
        );
    }

    // ---- Regression: bin_to_hex wide values ----

    #[test]
    fn test_bin_to_hex_256bit_zeros() {
        let bin = "0".repeat(256);
        assert_eq!(bin_to_hex(&bin), Some("0".to_string()));
    }

    #[test]
    fn test_bin_to_hex_256bit_ones() {
        let bin = "1".repeat(256);
        let hex = bin_to_hex(&bin).unwrap();
        // 256 bits of 1 = 64 hex F's
        assert_eq!(hex, "F".repeat(64));
    }

    #[test]
    fn test_bin_to_hex_non_multiple_of_4() {
        // 255 bits: partial leading nibble
        let bin = format!("1{}", "0".repeat(254));
        let hex = bin_to_hex(&bin).unwrap();
        assert_eq!(
            hex.chars().next(),
            Some('4'),
            "255-bit: first nibble should be 4 (0b100...)"
        );

        // 257 bits
        let bin = format!("1{}", "0".repeat(256));
        let hex = bin_to_hex(&bin).unwrap();
        assert!(hex.starts_with('1'), "257-bit: leading nibble should be 1");
        assert_eq!(hex.len(), 65, "257 bits = 65 hex chars");
    }

    // ---- Regression: format_value with mixed x/z ----

    #[test]
    fn test_format_value_mixed_xz() {
        assert_eq!(format_value("xxxx0000xxxx1111"), "xxxx0000xxxx1111");
        assert_eq!(format_value("0000zzzzxxxx0000"), "0000zzzzxxxx0000");
    }

    // ---- Property-based tests ----

    // bin_to_hex preserves numeric value for widths <= 128
    proptest! {
        #[test]
        fn prop_bin_to_hex_preserves_value(val in 0u128..=u128::MAX) {
            let bin = format!("{:b}", val);
            let hex = bin_to_hex(&bin).expect("valid binary should convert");
            let roundtrip = u128::from_str_radix(&hex, 16).expect("hex should parse back");
            prop_assert_eq!(val, roundtrip);
        }

        #[test]
        fn prop_format_value_stabilizes(val in "[01]{1,64}") {
            // format_value converts binary→hex. The hex output may itself
            // look like binary (e.g. "10"), so single-pass idempotency
            // doesn't hold. But it must stabilize after 2 passes.
            let once = format_value(&val);
            let twice = format_value(&once);
            let thrice = format_value(&twice);
            prop_assert_eq!(twice, thrice, "format_value must stabilize after 2 passes");
        }

        #[test]
        fn prop_format_value_never_panics(val in "\\PC{0,100}") {
            let _ = format_value(&val);
        }

        #[test]
        fn prop_values_match_symmetry_hex(
            a in "[0-9a-fA-F]{1,32}",
            b in "[0-9a-fA-F]{1,32}",
        ) {
            // For pure hex (no x/z), matching should be symmetric
            prop_assert_eq!(
                values_match(&a, &b),
                values_match(&b, &a),
                "values_match should be symmetric for pure hex"
            );
        }
    }

    // common_scope_prefix is a prefix of every input
    proptest! {
        #[test]
        fn prop_common_scope_prefix_is_prefix(
            names in prop::collection::vec("[a-z]{1,4}(\\.[a-z]{1,4}){0,5}", 1..10)
        ) {
            let prefix = crate::signal::common_scope_prefix(&names);
            for name in &names {
                prop_assert!(
                    name.starts_with(&prefix),
                    "prefix '{}' is not a prefix of '{}'", prefix, name
                );
            }
        }
    }

    // ---- Radix display control ----

    #[test]
    fn test_parse_radix_suffix() {
        assert_eq!(
            parse_radix_suffix("sig%d").unwrap(),
            ("sig".into(), Radix::Dec)
        );
        assert_eq!(
            parse_radix_suffix("sig").unwrap(),
            ("sig".into(), Radix::Hex)
        );
        assert_eq!(
            parse_radix_suffix("sig%b").unwrap(),
            ("sig".into(), Radix::Bin)
        );
        assert_eq!(
            parse_radix_suffix("sig%h").unwrap(),
            ("sig".into(), Radix::Hex)
        );
        assert_eq!(
            parse_radix_suffix("top.dut.coeff%d").unwrap(),
            ("top.dut.coeff".into(), Radix::Dec)
        );
    }

    #[test]
    fn test_parse_radix_suffix_rejects_unknown_radix() {
        // The silent-drop bug: `%u` is not a radix, so the pattern used to
        // keep the suffix, match no signal, and vanish from the result set.
        let err = parse_radix_suffix("expanded_key%u").unwrap_err();
        assert!(err.contains("unknown radix suffix '%u'"), "{}", err);
        assert!(err.contains("%h"), "{}", err);
    }

    #[test]
    fn test_parse_verilog_literal() {
        assert_eq!(parse_verilog_literal("'d255").unwrap().hex, "FF");
        assert_eq!(parse_verilog_literal("'d0").unwrap().hex, "0");
        assert_eq!(parse_verilog_literal("'b11111111").unwrap().hex, "FF");
        assert_eq!(parse_verilog_literal("'hFF").unwrap().hex, "FF");
        assert_eq!(parse_verilog_literal("'b10").unwrap().hex, "2");
        assert_eq!(parse_verilog_literal("'d256").unwrap().hex, "100");
        assert_eq!(parse_verilog_literal("8'd255").unwrap().hex, "FF");
        assert_eq!(parse_verilog_literal("'hx").unwrap().hex, "X");
        assert_eq!(parse_verilog_literal("'hz").unwrap().hex, "Z");
        for bad in ["'h_F", "'dxx", "'é1"] {
            let err = parse_verilog_literal(bad).unwrap_err();
            assert!(
                err.contains(&format!("invalid Verilog literal '{bad}'")),
                "{err}"
            );
        }
    }

    // ---- Bare-literal grammar (issue 2) ----

    #[test]
    fn parse_bare_decimal() {
        assert_eq!(parse_verilog_literal("0").unwrap().hex, "0");
        assert_eq!(parse_verilog_literal("1").unwrap().hex, "1");
        assert_eq!(parse_verilog_literal("255").unwrap().hex, "FF");
    }

    #[test]
    fn parse_width_prefixed() {
        assert_eq!(parse_verilog_literal("1'b1").unwrap().hex, "1");
        assert_eq!(parse_verilog_literal("13'h0C1C").unwrap().hex, "0C1C");
        assert_eq!(parse_verilog_literal("8'd255").unwrap().hex, "FF");
    }

    #[test]
    fn reject_bare_hex() {
        let err = parse_verilog_literal("C1C").unwrap_err();
        assert!(err.contains("decimal-only"), "expected hint: {}", err);
        let err = parse_verilog_literal("FF").unwrap_err();
        assert!(err.contains("decimal-only"), "expected hint: {}", err);
    }

    // ---- hex_slice (issue 4c) ----

    #[test]
    fn slice_value_extends_x_and_z() {
        assert_eq!(slice_value("x01", 8, 7, 6), "x");
        assert_eq!(slice_value("33", 8, 5, 4), "3");
        assert_eq!(slice_value("z1", 4, 3, 2), "z");
        assert_eq!(slice_value("0x1", 8, 7, 6), "0");
        assert_eq!(slice_value("1x0", 3, 2, 0), "1x0");
    }

    #[test]
    fn hex_slice_clean() {
        assert_eq!(hex_slice("0FAB", 16, 7, 0), "AB");
        assert_eq!(hex_slice("0FAB", 16, 15, 8), "0F");
        assert_eq!(hex_slice("0FAB", 16, 15, 0), "0FAB");
    }

    #[test]
    fn hex_slice_preserves_xz_in_range() {
        // X bits in upper byte, slice lower 13 bits → clean hex output.
        assert_eq!(hex_slice("XX0C1C", 24, 12, 0), "0C1C");
    }

    #[test]
    fn hex_slice_strips_xz_outside_range() {
        // The X bits are above the slice — they must not bleed into output.
        let out = hex_slice("XX0C1C", 24, 12, 0);
        assert!(
            !out.contains('X') && !out.contains('x'),
            "X leaked into output: {}",
            out
        );
    }

    #[test]
    fn hex_slice_xz_in_range_preserved() {
        // X bit *inside* the slice range → output must contain X.
        let out = hex_slice("0FXB", 16, 7, 0);
        assert!(
            out.to_ascii_uppercase().contains('X'),
            "expected X in output: {}",
            out
        );
    }

    #[test]
    fn hex_slice_binary_input() {
        // 24-bit VCD raw form: 8 X bits at top, then lower 13 bits = 0x0C1C.
        //   bits 23..16 = X       (8 chars)
        //   bits 15..13 = 000     (3 chars, padding)
        //   bits 12..0  = 0x0C1C  (13 chars: "0110000011100")
        let bin = "xxxxxxxx0000110000011100";
        assert_eq!(bin.len(), 24);
        let out = hex_slice(bin, 24, 12, 0);
        assert_eq!(out, "0C1C");
    }

    #[test]
    fn test_format_value_with_radix_hex() {
        assert_eq!(format_value_with_radix("FF", 8, Radix::Hex), "FF");
        assert_eq!(format_value_with_radix("0", 1, Radix::Hex), "0");
    }

    #[test]
    fn test_format_value_with_radix_dec() {
        assert_eq!(format_value_with_radix("FF", 8, Radix::Dec), "255");
        assert_eq!(format_value_with_radix("0", 8, Radix::Dec), "0");
        assert_eq!(format_value_with_radix("A", 8, Radix::Dec), "10");
        assert_eq!(format_value_with_radix("100", 16, Radix::Dec), "256");
    }

    #[test]
    fn test_format_value_with_radix_bin() {
        assert_eq!(format_value_with_radix("FF", 8, Radix::Bin), "11111111");
        assert_eq!(format_value_with_radix("0", 8, Radix::Bin), "0");
        assert_eq!(format_value_with_radix("A", 8, Radix::Bin), "1010");
    }

    #[test]
    fn test_format_value_with_radix_xz_passthrough() {
        assert_eq!(format_value_with_radix("xxxx", 8, Radix::Dec), "xxxx");
        assert_eq!(format_value_with_radix("zzzz", 8, Radix::Bin), "zzzz");
    }

    #[test]
    fn test_format_value_with_radix_256bit() {
        let hex256 = "F".repeat(64); // 256-bit all-ones
        let dec = format_value_with_radix(&hex256, 256, Radix::Dec);
        assert!(
            dec.starts_with("1157920892373161954235709850086879078532699846656405"),
            "256-bit dec: {}",
            dec
        );
    }

    proptest! {
        #[test]
        fn prop_radix_roundtrip_dec(val in 0u64..=u64::MAX) {
            let hex = format!("{:X}", val);
            let dec = format_value_with_radix(&hex, 64, Radix::Dec);
            let back = parse_verilog_literal(&format!("'d{}", dec)).unwrap().hex;
            prop_assert!(
                canonical_hex_eq(&hex, &back),
                "roundtrip failed: {} -> {} -> {}", hex, dec, back
            );
        }

        #[test]
        fn prop_radix_roundtrip_bin(val in 0u64..=u64::MAX) {
            let hex = format!("{:X}", val);
            let bin = format_value_with_radix(&hex, 64, Radix::Bin);
            let back = parse_verilog_literal(&format!("'b{}", bin)).unwrap().hex;
            prop_assert!(
                canonical_hex_eq(&hex, &back),
                "roundtrip failed: {} -> {} -> {}", hex, bin, back
            );
        }
    }
}

#[cfg(test)]
mod exact_time_tests {
    use super::*;

    #[test]
    fn time_token_exact_integer_identity() {
        for n in (0..=100_000).chain([1_369_600, (1_i64 << 53) + 1, i64::MAX, i64::MIN]) {
            assert_eq!(TimeToken::Pico(n).resolve_to_tick(Some(-12)), Ok(n));
        }
        for power in 0..=18 {
            let n = 10_i64.pow(power);
            for value in [n - 1, n, n + 1] {
                assert_eq!(TimeToken::Pico(value).resolve_to_tick(Some(-12)), Ok(value));
            }
        }
    }

    #[test]
    fn time_token_exact_units_and_floor() {
        for (token, unit) in [
            (TimeToken::Pico(1500), -12),
            (TimeToken::Nano(1500), -9),
            (TimeToken::Micro(1500), -6),
            (TimeToken::Milli(1500), -3),
        ] {
            for exponent in [-12, -9, -6] {
                let delta: i32 = unit - exponent;
                let expected = if delta >= 0 {
                    1500 * 10_i64.pow(delta as u32)
                } else {
                    1500 / 10_i64.pow((-delta) as u32)
                };
                assert_eq!(token.resolve_to_tick(Some(exponent as i8)), Ok(expected));
            }
        }
        assert_eq!(TimeToken::Pico(1500).resolve_to_tick(Some(-9)), Ok(1));
        assert_eq!(TimeToken::Pico(-1500).resolve_to_tick(Some(-9)), Ok(-2));
        assert_eq!(
            TimeToken::Pico(i64::MIN).resolve_to_tick(Some(-11)),
            Ok(-922_337_203_685_477_581)
        );
        for exponent in i8::MIN..=i8::MAX {
            assert_eq!(TimeToken::Milli(0).resolve_to_tick(Some(exponent)), Ok(0));
        }
        assert_eq!(TimeToken::Pico(1).resolve_to_tick(Some(i8::MAX)), Ok(0));
        assert_eq!(TimeToken::Pico(-1).resolve_to_tick(Some(i8::MAX)), Ok(-1));
        assert!(TimeToken::Milli(1).resolve_to_tick(Some(i8::MIN)).is_err());
        for exponent in [-11, -10] {
            assert_eq!(
                TimeToken::Pico(100).resolve_to_tick(Some(exponent)),
                Ok(10_i64.pow((-12 - exponent + 2) as u32))
            );
        }
    }

    #[test]
    fn format_tick_time_keeps_exact_nanoseconds() {
        let cases: &[(u64, Option<i8>, &str)] = &[
            (6400, Some(-12), "6.4ns"),
            (10000, Some(-12), "10ns"),
            (500, Some(-12), "0.5ns"),
            (0, Some(-12), "0ns"),
            (3, Some(-8), "30ns"),
            (123456789, Some(-15), "123.456789ns"),
            (5, Some(-6), "5000ns"),
            (6400, None, "6400 ticks"),
        ];
        for (ticks, exponent, expected) in cases {
            assert_eq!(format_tick_time(*ticks, *exponent), *expected);
        }
    }

    #[test]
    fn time_token_exact_destination_bounds_and_metadata() {
        assert_eq!(
            TimeToken::Tick(i64::MIN).resolve_to_tick(None),
            Ok(i64::MIN)
        );
        assert!(TimeToken::Nano(1).resolve_to_tick(None).is_err());
        assert!(TimeToken::Cycle(1).resolve_to_tick(Some(-9)).is_err());
        assert!(TimeToken::Nano(i64::MAX)
            .resolve_to_tick(Some(-12))
            .is_err());
        assert_eq!(
            nanoseconds_to_tick(10_000_000_000_000_000, Some(-12)),
            Ok(10_000_000_000_000_000_000)
        );
        assert_eq!(nanoseconds_to_tick(u64::MAX, Some(-9)), Ok(u64::MAX));
        assert!(nanoseconds_to_tick(u64::MAX / 1000 + 1, Some(-12)).is_err());
        assert_eq!(nanoseconds_to_tick(123, None), Ok(123));
        assert!(TimeToken::parse("9223372036854775808ps", true).is_err());
    }
    #[test]
    fn time_token_exact_scaled_boundary_neighbors() {
        let max = i64::MAX / 1000;
        assert_eq!(
            TimeToken::Nano(max).resolve_to_tick(Some(-12)),
            Ok(max * 1000)
        );
        assert!(TimeToken::Nano(max + 1).resolve_to_tick(Some(-12)).is_err());
        let min = i64::MIN / 1000;
        assert_eq!(
            TimeToken::Nano(min).resolve_to_tick(Some(-12)),
            Ok(min * 1000)
        );
        assert!(TimeToken::Nano(min - 1).resolve_to_tick(Some(-12)).is_err());
        let max = u64::MAX / 1000;
        assert_eq!(nanoseconds_to_tick(max, Some(-12)), Ok(max * 1000));
        assert!(nanoseconds_to_tick(max + 1, Some(-12)).is_err());
        for n in [
            i64::MIN,
            -1001,
            -1000,
            -999,
            -1,
            1,
            999,
            1000,
            1001,
            i64::MAX,
        ] {
            assert_eq!(
                TimeToken::Pico(n).resolve_to_tick(Some(-9)),
                Ok(n.div_euclid(1000))
            );
        }
    }
}
