//! Differential coverage for the timestamp-chunked parallel VCD builder.

use std::collections::BTreeMap;
use std::fs;
use std::io::BufReader;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use bwave::cache::ColumnCache;
use bwave::fst::FstBuildHandler;
use bwave::parser::parse_header;
use upstream_fst_reader::{FstFilter, FstReader, FstSignalValue};

static TEST_COUNTER: AtomicUsize = AtomicUsize::new(0);

fn fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(name)
}

fn build(input: &Path, parallel: Option<(usize, usize)>, suffix: &str) -> PathBuf {
    let number = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
    let output = std::env::temp_dir().join(format!(
        "bwave_parallel_diff_{}_{}_{}.fst",
        std::process::id(),
        number,
        suffix
    ));
    let file = fs::File::open(input).unwrap();
    let mut reader = BufReader::new(file);
    let header = parse_header(&mut reader);
    let mut handler = FstBuildHandler::new(&header, None, &output).unwrap();
    match parallel {
        Some((chunk, section)) => handler
            .parse_bytes_parallel(&mut reader, None, 1, 1, 3, chunk, section, None)
            .unwrap(),
        None => handler.parse_bytes(&mut reader, None).unwrap(),
    }
    handler.finalize_and_write().unwrap();
    output
}

fn assert_semantically_equal(serial: &ColumnCache, parallel: &ColumnCache, fixture: &str) {
    assert_eq!(serial.sim_end_tick, parallel.sim_end_tick, "{fixture}");
    assert_eq!(serial.ticks_to_ns, parallel.ticks_to_ns, "{fixture}");
    assert_eq!(
        serial.timescale_exponent, parallel.timescale_exponent,
        "{fixture}"
    );
    assert_eq!(serial.timescale_str, parallel.timescale_str, "{fixture}");
    assert_eq!(
        serial.clock_period_ticks, parallel.clock_period_ticks,
        "{fixture}"
    );
    assert_eq!(
        serial.first_rise_tick, parallel.first_rise_tick,
        "{fixture}"
    );
    assert_eq!(serial.clock_id, parallel.clock_id, "{fixture}");
    assert_eq!(
        serial.clock_before_reset_at_deassert, parallel.clock_before_reset_at_deassert,
        "{fixture}"
    );
    assert_eq!(
        serial.clock_table.len(),
        parallel.clock_table.len(),
        "{fixture}"
    );
    for (left, right) in serial.clock_table.iter().zip(&parallel.clock_table) {
        assert_eq!(left.period, right.period, "{fixture}");
        assert_eq!(left.first_rise, right.first_rise, "{fixture}");
        assert_eq!(left.id, right.id, "{fixture}");
    }
    assert_eq!(serial.signals.len(), parallel.signals.len(), "{fixture}");
    for (index, (left, right)) in serial.signals.iter().zip(&parallel.signals).enumerate() {
        assert_eq!(left.name, right.name, "{fixture}, signal {index}");
        assert_eq!(left.width, right.width, "{fixture}, signal {index}");
        assert_eq!(left.var_type, right.var_type, "{fixture}, signal {index}");
        assert_eq!(
            serial.read_transitions(index),
            parallel.read_transitions(index),
            "{fixture}, signal {}",
            left.name
        );
    }
}

/// `(start, end, first time-table entry)` of every value-change block.
fn sections(path: &Path) -> Vec<(u64, u64, Option<u64>)> {
    let bytes = fs::read(path).unwrap();
    let be = |at: usize| u64::from_be_bytes(bytes[at..at + 8].try_into().unwrap());
    let mut found = Vec::new();
    let mut pos = 0;
    while pos < bytes.len() {
        let end = pos + 1 + be(pos + 1) as usize;
        if [1, 5, 8].contains(&bytes[pos]) {
            let (raw, packed, entries) = (be(end - 24), be(end - 16), be(end - 8));
            let table = &bytes[end - 24 - packed as usize..end - 24];
            let table = if raw == packed {
                table.to_vec()
            } else {
                miniz_oxide::inflate::decompress_to_vec_zlib(table).unwrap()
            };
            let first = (entries > 0).then(|| {
                let mut value = 0;
                for (i, byte) in table.iter().enumerate() {
                    value |= u64::from(byte & 0x7f) << (7 * i);
                    if byte & 0x80 == 0 {
                        break;
                    }
                }
                value
            });
            found.push((be(pos + 9), be(pos + 17), first));
        }
        pos = end;
    }
    found
}

type Window = (BTreeMap<usize, Vec<u8>>, Vec<(u64, usize, Vec<u8>)>);

/// Values in effect at `at` and later changes, read with unpatched `fst-reader`.
fn upstream_read(path: &Path, from: u64, at: u64) -> Window {
    let mut reader = FstReader::open(BufReader::new(fs::File::open(path).unwrap())).unwrap();
    let (mut current, mut later) = (BTreeMap::new(), Vec::new());
    let filter = FstFilter::filter_time(from, u64::MAX);
    reader
        .read_signals(&filter, |time, handle, value| -> Result<(), ()> {
            let value = match value {
                FstSignalValue::String(text) => text.to_vec(),
                FstSignalValue::Real(real) => real.to_bits().to_be_bytes().to_vec(),
            };
            if time <= at {
                current.insert(handle.get_index(), value);
            } else {
                later.push((time, handle.get_index(), value));
            }
            Ok(())
        })
        .unwrap();
    later.sort();
    (current, later)
}

fn assert_upstream_window_reads(serial: &Path, parallel: &Path, fixture: &str) {
    let found = sections(parallel);
    assert!(found.len() >= 3, "{fixture}: {found:?}");
    for &(start, end, first) in found.iter().skip(1) {
        assert!(first > Some(start), "{fixture}: section at {start}");
        for window in [start, start + 1, (start + end) / 2] {
            assert_eq!(
                upstream_read(parallel, window, window),
                upstream_read(serial, 0, window),
                "{fixture}: upstream window from {window}"
            );
        }
    }
}

#[test]
fn fixture_matrix_matches_serial_and_parallel_output_is_deterministic() {
    let fixtures = [
        "small_clocked.vcd",
        "test_aliases.vcd",
        "test_dumpvars.vcd",
        "test_multiline_var.vcd",
        "test_non_monotonic.vcd",
        "test_real_values.vcd",
        "test_unpacked_array.vcd",
        "test_verilator_quirks.vcd",
        "test_wide_signals.vcd",
        "test_wide_xz_outside_slice.vcd",
        "test_xcelium_dialect.vcd",
        "test_xz.vcd",
        "test_mixed_form_repro.vcd",
        "test_mixed_forms.vcd",
        "test_section_repeat_timestamp.vcd",
        "test_section_lower_timestamp.vcd",
        "test_time_table_tie.vcd",
    ];
    // Deliberately tiny targets exercise many boundaries and queue wraps.
    let tiny = Some((31, 89));

    for name in fixtures {
        let input = fixture(name);
        let serial_path = build(&input, None, "serial");
        let parallel_a_path = build(&input, tiny, "parallel_a");
        let parallel_b_path = build(&input, tiny, "parallel_b");

        let serial = ColumnCache::load_from_file(&serial_path).unwrap();
        let parallel = ColumnCache::load_from_file(&parallel_a_path).unwrap();
        assert_semantically_equal(&serial, &parallel, name);
        if name.starts_with("test_section_") || name == "small_clocked.vcd" {
            assert_upstream_window_reads(&serial_path, &parallel_a_path, name);
        }
        let marker = concat!("bwave ", env!("CARGO_PKG_VERSION"), " upstream-sections");
        for path in [&serial_path, &parallel_a_path] {
            let file = BufReader::new(fs::File::open(path).unwrap());
            let version = FstReader::open(file).unwrap().get_header().version;
            assert_eq!(version, marker, "{name}");
        }
        if name == "test_mixed_form_repro.vcd" {
            let want: Vec<(u64, String)> = [(0, "0"), (5, "1"), (10, "0"), (15, "1"), (20, "0")]
                .iter()
                .map(|&(tick, value)| (tick, value.to_string()))
                .collect();
            assert_eq!(serial.read_transitions(0), want);
        }
        assert_eq!(
            fs::read(&parallel_a_path).unwrap(),
            fs::read(&parallel_b_path).unwrap(),
            "parallel output changed between identical builds of {name}"
        );

        drop(serial);
        drop(parallel);
        for path in [serial_path, parallel_a_path, parallel_b_path] {
            let _ = fs::remove_file(path);
        }
    }
}
