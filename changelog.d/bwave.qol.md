- **B-Wave.** `bwave register`, `markers`, `@ALIAS` queries and marker names in
  time arguments run in the native binary in one process. `bwave list` shows 400
  signals by default. A query on an alias or the default session caps `--limit`
  at 10000 with a warning; an explicit store path has no cap. In
  `--format json`, a `list` with no match adds `data.suggestions`, and `value`
  adds `"past_end": true` for a time past the end of the trace.
