# Synthesis fixture recipes

This runbook gives an agent running a QA mission on the ASIC Synthesis Flow the
fixture's layout, its staging, and how to read its expected results. The
[`synth` mission](../../missions/synth/MISSION.md) uses it.
`<asset>` below is `qa/shared/synth/` in the Booley checkout under test.

## Fixture

`<asset>/project/` is a small Project with one core file, `synth.core`. Each
Target exists for one behavior of the Flow:

| Target | Mode | Design | What it shows |
|---|---|---|---|
| `synth_reuse` | physical | `rtl/reuse_top.sv`, `rtl/reuse_defs.svh` | Size set by the RTL, an included header and a define |
| `synth_rom` | physical | `rtl/rom_top.sv`, `mem/rom.hex` | A memory initialization file under the default frontend |
| `synth_plain` | physical | `rtl/plain.v` | Plain Verilog that `sv2v`, `slang` and `verilog` all accept |
| `synth_timing` | physical | `rtl/timing_top.sv` | Worst path between registers, another worst path overall, unconstrained ports |
| `synth_miss` | physical | `rtl/plain.v` | A timing miss |
| `synth_no_sdc` | physical | `rtl/plain.v` | No SDC fileset |
| `synth_area` | logical | `rtl/area_top.sv` | One large and four small submodule instances, flattened |
| `synth_area_modules` | logical | `rtl/area_top.sv` | The same with `flatten: false`, which prints the area list |
| `synth_waived` | logical | `rtl/structures.sv` | A waived latch and a waived loop |
| `synth_latch`, `synth_loop` | logical | `rtl/structures.sv` | The same structures in modules without a waiver |
| `synth_multi` | logical | `rtl/structures.sv` | A multi-driven net in a module that has a waiver |
| `synth_syntax` | logical | `rtl/syntax_error.sv` | A syntax error |

A mission can rely on the Target, module, port and register names, and on
these places to edit in its own copy:

| Edit | Effect |
|---|---|
| `LOGIC_TAPS` in `rtl/reuse_top.sv`, `HEADER_TAPS` in `rtl/reuse_defs.svh`, or the default of `DEFINE_TAPS` in `synth.core` | Each step up adds 8 registers to `synth_reuse` |
| Word 0 of `mem/rom.hex`, from `0` to `f` | Every output bit of `synth_rom` then depends on the whole address, which needs gates |
| The clock period in `sdc/clk.sdc` | Moves the slack of `synth_reuse`, `synth_rom` and `synth_plain`; Yosys does not read it |

## Staging

1. Copy `<asset>/project/` as a fresh disposable Project (add it to
   `resources.md`) and initialize it through the documented public route.
2. Append `project-data/synth-waivers.toml` to `config/booley.toml` in the
   Booley Directory the Project resolves (never assume `.booley`). Enable no
   Feature Flag here: a candidate that does not register the flag refuses the
   whole configuration. The mission adds it.
3. Commit the fixture and the initialized Project files.
4. Run `booley flow synth --target <T>` once for each Target, through
   `booley session enter -- ...` from the host, and compare the run with
   `expected.json`. The whole set takes about a minute.

Never edit the fixture or `expected.json` to make a run match: a mismatch is
the finding.

## Reading `expected.json`

Written by hand from the fixture and `docs/user/FLOW-SYNTH.md`, never copied
from a run. Each Target has the `verdict` and `exit` code of a plain run of the
unedited fixture, the `modules` of its design with the top first, and `facts`.
The `rule` beside each expectation says what it follows from. When the rule is
wrong, the finding is a `qa-bug`.
`facts` does not list everything a run prints, such as unused-waiver `NOTE`s of
other Targets, so an unlisted line alone is not a mismatch.

A Target whose verdict is `PASS` is meant to be clean, so `WARN` there is a
finding. `expected.json` holds no area or slack number, because those change
with the tool versions; compare such numbers only between two runs.

| Fact | Where a run shows it |
|---|---|
| `registers`, `gates` | The last cell table Yosys prints in the run's `run.log`: cells named `*DFF*`, and all other library cells. Names that start with `$` are not library cells |
| `worst_reg2reg`, `worst_overall` | The `worst reg2reg path` and `worst overall path` lines. `start` and `end` list the accepted names; the bit index is free |
| `io_bound_note`, `unconstrained` | The notes below the table; `run.log` lists the unconstrained ports |
| `setup_slack`, `crit_path` | The columns of the result table |
| `area_by_module` | The area list, in this order |
| `waived`, `critical`, `unused_waivers` | The `WAIVED`, `CRITICAL` and unused-waiver `NOTE` lines, as module and kind |
| `message` | Text anywhere in the terminal output: the error, the `RESULT` line, a note such as `OVERRIDE`, or a `Status` cell |

`synth_no_sdc` stops before it has a result table or a `RESULT` line: its
`ERROR` is the message and exit code 2.

## Reading `relations`

Each relation compares a second run with a plain run of the same `target` on the
committed fixture just before it. `verdict` and `exit` of the Target apply to
the second run unless the relation gives its own.

| Key | Meaning |
|---|---|
| `target` | The Target of both runs |
| `edit` | Replace `from`, which occurs once in `file`, with `to` |
| `options` | Flow options of the second run |
| `before` | Options of an extra run between the edit and the second run |
| `undo` | The edited state runs once and the edit is undone before the second run |
| `config` | `[flows.synth]` keys set for the second run |
| `baseline` | The second run uses `--baseline`, and there is no separate plain run. `unedited`: leave the edit uncommitted and compare with `HEAD`. `edited`: commit the edit, return to the committed fixture and compare with that commit |
| `reuse` | Per stage, `reused` or `runs`; a stage left out is not judged |
| `moves` | `registers` and `gates` as a number are the difference from the plain run. `up`, `down` or `same` is a direction; for `area_delta` it is the sign of the Δ column |
| `facts` | As above; null, `false` or an empty list means the line must be absent |
| `rule` | `doc` is `docs/user/FLOW-SYNTH.md`, `flag` the `synth-yosys-reuse` contract |

- Restore the committed fixture before each relation. An edit whose `file` is
  `project-data/synth-waivers.toml` goes into the staged `booley.toml`.
- A stage is `reused` when the run prints its `REUSED` line, else it `runs`.
- In a candidate that still registers `synth-yosys-reuse` but does not have it
  enabled, Yosys always runs: only the OpenROAD column applies.
