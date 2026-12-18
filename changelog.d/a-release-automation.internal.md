- **Release automation and cold builds.** Added `changelog.d/` fragments
  (`next-minor/` for minor releases), build-time `CHANGELOG.md` packaging, and
  `.github/scripts/release.py` readiness, preparation, tagging, publication
  verification, and demo-repin tooling
  ([#3828](https://github.com/boldaxolotl/Booley/issues/3828),
  [#4356](https://github.com/boldaxolotl/Booley/issues/4356),
  [#5994](https://github.com/boldaxolotl/Booley/issues/5994)). Release builds
  for PyPI, B-Wave, and Sandbox Images no longer restore CI caches.
