- **Automatic state retention.** Flow starts prune `common/job_logs/` sessions
  and Flow reports/transcripts older than 30 days (`[retention]`
  `job_logs_days`, `flow_reports_days`) and unused build trees older than 14
  days (`build_trees_days`; Lint and `booley targets` trees stay on Windows).
  Set any key to `0` to disable; active, resumable, latest, and `measure
  --target` artifacts stay
  ([#7248](https://github.com/boldaxolotl/booley/issues/7248),
  [#7254](https://github.com/boldaxolotl/booley/issues/7254),
  [#7255](https://github.com/boldaxolotl/booley/issues/7255)).
