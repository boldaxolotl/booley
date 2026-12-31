# Recorded nextpnr structure check

`recorded.json` holds, for each small design, its RTL, its findings, and the
files `structure.ys` of a nextpnr build wrote for it: `structure.json`,
`elaborated.json` and `drivers.txt`. `tests/flows/fpga/test_flow.py` judges
the files, so the reader is covered without Yosys.
`tests/docker/test_sandbox_ecp5_e2e.py` builds the same RTL in the Sandbox
Image and expects the same findings.

Recorded with the Sandbox Image's Yosys 0.71+ (git sha1 b4c586fd3). To record
a design again, build it there and copy the three files from the build
directory.
