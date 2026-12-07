# Third-Party Notices

Booley is licensed under Apache-2.0. This document covers third-party notices
for the Sandbox Image electronic design automation (EDA) tools, setup
downloads, and `bwave` components identified below, each governed by its own
terms. Those terms apply only to the identified third-party material and are
not replaced by Booley's license.

Python packages installed as dependencies are separate distributions and carry
their own metadata and license files. Programs installed while building the
Sandbox Image likewise retain the notices shipped by their operating-system or
upstream packages.

## Sandbox tool: OpenROAD and OpenSTA

The Sandbox Image includes the OpenROAD executable from the official,
digest-pinned `openroad/ubuntu26.04` Open Container Initiative (OCI) artifact.
The selected artifact maps to OpenROAD 26Q4 source commit
`c4d317e4fa2398b9880920a1411c20258a2175a9`. Its Corresponding Source
(excluding build/install outputs and regression-fixture data) accompanies the
executable at
`/usr/local/share/doc/openroad/OpenROAD-c4d317e4fa2398b9880920a1411c20258a2175a9.tar.xz`,
with recursive revisions in `source-manifest.json` in the same directory.
The licenses are `/usr/local/share/doc/openroad/LICENSE` and
`/usr/local/share/doc/openroad/OpenSTA-LICENSE`.
`/usr/local/share/doc/openroad/BOOLEY-SOURCE.txt` records the source commit
revision and the in-image Corresponding Source archive, recursive source
manifest, and license paths; the pinned OCI artifact digest is recorded in the
`io.booley.openroad.builder-artifact` image label.

OpenROAD's top-level code is BSD-3-Clause. Its binary links OpenSTA, whose
open-source license is GPL-3.0; a separate commercial OpenSTA license is
available from Parallax Software. Booley treats its public image as GPLv3
object-code distribution: the exact Corresponding Source remains in the image
beside the executable. This is a redistribution constraint on the OpenROAD
program, not a replacement for Booley's Apache-2.0 license.

### OpenROAD BSD-3-Clause

Copyright (c) 2018-2025, The OpenROAD Authors. All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice,
   this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its contributors
   may be used to endorse or promote products derived from this software
   without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.

## Optional setup download: Nangate Open Cell Library

Booley does **not** distribute the Nangate Open Cell Library in its repository,
Python packages, or Sandbox Image. `booley bootstrap` downloads four files from
a pinned OpenROAD revision into the user's local Booley cache for the
application-specific integrated circuit (ASIC) synthesis flow. The cache is
mounted read-only into the Sandbox, includes the license statement below, and
holds these four files:

- `Nangate45_typ.lib`
- `Nangate45_stdcell.lef`
- `Nangate45_tech.lef`
- `Nangate45.rc`

The library is intended for universities, research, education, and Si2.org
members and is not intended for commercial use. Demonstrations of commercial
EDA tools must identify Nangate as the library's developer. Benchmarking it
against another library or standard-cell set is prohibited except in
collaboration with Nangate or another provider of an optimized,
production-ready process design kit (PDK).

### LicenseRef-Nangate-OCL-1.0

Nangate Open Cell Library License, Version 1.0 (February 20, 2008)

Permission is hereby granted, free of charge, to any person or organization
obtaining a copy of the Open Cell Library and accompanying documentation (the
"Library") covered by this license to use, reproduce, display, distribute,
execute, and transmit the Library, and to prepare derivative works of the
Library, and to permit third-parties to whom the Library is furnished to do so,
all subject to the following:

The copyright notices in the Library and this entire statement, including the
above license grant, this restriction and the following disclaimer, must be
included in all copies of the Library, in whole or in part, and all derivative
works of the Library, unless such copies or derivative works are solely in the
form of machine-executable object code generated by a source language
processor. The library has been generated using a non-optimized open PDK and is
not suited for any commercial purpose. Measuring or benchmarking the Library
against any other library or standard cell set is prohibited. Any meaningful
library benchmarking must be done in collaboration with Nangate or other
providers of optimized and production-ready PDKs.

THE LIBRARY IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE, TITLE AND NON-INFRINGEMENT. IN NO EVENT SHALL
THE COPYRIGHT HOLDERS OR ANYONE DISTRIBUTING THE LIBRARY BE LIABLE FOR ANY
DAMAGES OR OTHER LIABILITY, WHETHER IN CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE LIBRARY OR THE USE OR OTHER DEALINGS IN
THE LIBRARY.

## bwave native executable

The `bwave` executable statically links Rust crates recorded in
`crates/bwave/Cargo.lock`. The dependency versions below describe the lockfile at
Booley 0.5.1. Where a crate offers a choice of licenses, this distribution uses
the license named by the group.

### BSD-3-Clause

- `fst-reader 0.17.1` — Copyright (c) 2023, The Regents of the University of California
- `fst-writer 0.3.1` — Copyright (c) 2024, Cornell University

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the applicable copyright
   notice, this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the applicable copyright
   notice, this list of conditions and the following disclaimer in the
   documentation and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its contributors
   may be used to endorse or promote products derived from this software
   without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

### MIT

- `aho-corasick 1.1.4`, `globset 0.4.21`, and `memchr 2.8.3` — Copyright (c) 2015 Andrew Gallant
- `include_dir 0.7.4` and `include_dir_macros 0.7.4`
- `lz4_flex 0.11.6` and `lz4_flex 0.13.1` — Copyright (c) 2020 Pascal Seitz
- `schemars 1.2.3` and `schemars_derive 1.2.3` — Copyright (c) 2019 Graham Esau
- `strsim 0.11.1` — Copyright (c) 2015 Danny Guo; Copyright (c) 2016 Titus Wormer; Copyright (c) 2018 Akash Kurdekar
- `twox-hash 2.1.2` — Copyright (c) 2015 Jake Goulding
- `winnow 1.0.3`
- `zmij 1.0.21`

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to do
so, subject to the following conditions:

The applicable copyright notice and this permission notice shall be included
in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

### Apache-2.0

The following crates are distributed under Apache-2.0. The complete
Apache-2.0 terms are in the repository's `LICENSE` file.

- `adler2 2.0.1`
- `anstream 1.0.0`, `anstyle 1.0.14`, `anstyle-parse 1.0.0`, `anstyle-query 1.1.5`, `colorchoice 1.0.5`, `is_terminal_polyfill 1.70.2`, and Windows-only `anstyle-wincon 3.0.11` and `once_cell_polyfill 1.70.2`
- `bitflags 2.11.1`
- `bstr 1.12.1`
- `cfg-if 1.0.4`
- `clap 4.6.7`, `clap_builder 4.6.7`, `clap_derive 4.6.7`, and `clap_lex 1.1.0`
- `crossbeam-deque 0.8.6`, `crossbeam-epoch 0.9.18`, and `crossbeam-utils 0.8.21`
- `fastrand 2.4.1`, `getrandom 0.4.2`, `libc 0.2.191`, `once_cell 1.21.4`, and `tempfile 3.27.0`
- `rustix 1.1.4` and `linux-raw-sys 0.12.1`
- `dyn-clone 1.0.20`, `ref-cast 1.0.27`, `ref-cast-impl 1.0.27`, and `serde_derive_internals 0.30.0`
- `either 1.15.0`, `equivalent 1.0.2`, `hashbrown 0.17.1`, `heck 0.5.0`, and `indexmap 2.14.0`
- `itoa 1.0.18`, `log 0.4.29`, `miniz_oxide 0.8.9`, and `miniz_oxide 0.9.1`
- `num_enum 0.7.6`, `num_enum_derive 0.7.6`, `proc-macro-crate 3.5.0`, `proc-macro2 1.0.106`, `quote 1.0.45`, `syn 2.0.117`, and `syn 3.0.10`
- `rayon 1.12.0` and `rayon-core 1.13.0`
- `regex-automata 0.4.18`, `regex-syntax 0.8.10`, `rustc-hash 2.1.3`, and `rustversion 1.0.22`
- `serde 1.0.229`, `serde_core 1.0.229`, `serde_derive 1.0.229`, and `serde_json 1.0.154`
- `thiserror 2.0.18` and `thiserror-impl 2.0.18`
- `toml_datetime 1.1.1+spec-1.1.0`, `toml_edit 0.25.12+spec-1.1.0`, and `toml_parser 1.1.2+spec-1.1.0`
- `unicode-ident 1.0.24` and `utf8parse 0.2.2`
- Windows-only `windows-link`, `windows-sys`, and `windows-targets` crates and their architecture-specific target crates

### Unicode-3.0

`unicode-ident 1.0.24` additionally contains Unicode data under the following
terms:

UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2023 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY DOWNLOADING,
INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR SOFTWARE, YOU
UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE TERMS AND CONDITIONS
OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT DOWNLOAD, INSTALL, COPY,
DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a copy of
data files and any associated documentation (the "Data Files") or software and
any associated documentation (the "Software") to deal in the Data Files or
Software without restriction, including without limitation the rights to use,
copy, modify, merge, publish, distribute, and/or sell copies of the Data Files
or Software, and to permit persons to whom the Data Files or Software are
furnished to do so, provided that either (a) this copyright and permission
notice appear with all copies of the Data Files or Software, or (b) this
copyright and permission notice appear in associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF THIRD
PARTY RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE BE
LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES, OR ANY
DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN
CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall not be
used in advertising or otherwise to promote the sale, use or other dealings in
these Data Files or Software without prior written authorization of the
copyright holder.
