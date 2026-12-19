#![no_main]

use std::hint::black_box;
use std::io::{BufReader, Cursor};

use bwave::parser::try_parse_header;
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let mut reader = BufReader::new(Cursor::new(data));
    let _ = black_box(try_parse_header(&mut reader));
});
