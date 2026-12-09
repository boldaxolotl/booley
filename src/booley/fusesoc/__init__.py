"""FuseSoC integration and Stealth core helpers."""

from booley.fusesoc import simplesat_compat

# Before any submodule imports fusesoc.coremanager, which imports simplesat (#7146).
simplesat_compat.install()
