# Verification and benchmark report

[
  {
    "mode": "native",
    "mean_seconds": 0.002924360000906745,
    "output_bytes": 685
  },
  {
    "mode": "bounded",
    "mean_seconds": 0.04500454840090242,
    "output_bytes": 53
  }
]

Same baseline, five trials each, git tree listing. The bounded command discards useful listing
content and is appropriate only when its successful output is unnecessary. This is an output-size
demonstration, not an equivalent symbol-navigation or task-completion benchmark.
Application files matched baseline byte-for-byte; Python AST syntax checks passed.
Setup passed twice. Rollback confirms no installed state.
Failure sentinel preserved traceback and exit code 1.
Application integration tests were skipped because existing scripts call the exchange.
No application regression PASS is claimed.
No optional third-party packages, hooks, MCP servers, telemetry or daemons installed.
Python standard library helpers only. User and production configurations untouched.
Full A–G task benchmarks, model token usage, CPU/peak RAM and sustained performance remain unmeasured.
Five-hour quota savings could not be measured directly.
Optional tool source audits remain incomplete, so no security approval is claimed.
Native compaction usage and repository skill discovery were not end-to-end verified.
