# Operating guide
Run python tools/dev/setup.py after checkout and python tools/dev/verify.py before delivery.
Both work offline with Python standard library and Git. Setup is stateless and idempotent.
Run python tools/dev/run.py COMMAND ARGUMENTS for commands whose success output is unnecessary.
Use the native command when successful output contains needed evidence. Failure output is complete.
Output is held in an automatically deleted temporary file, not retained as a permanent log.
Never pass secrets into commands or print sensitive logs. This helper is not a redactor.
Very large outputs consume temporary disk; use targeted commands rather than unbounded captures.
Run python tools/dev/rollback.py to confirm there is no installed state.
To remove repository additions, revert the dedicated tooling commit on a branch.
AGENTS.md and .agents/skills are repository instruction artifacts. Actual client discovery
and activation must be verified in the consuming Codex session.
No Cloud setup setting or user MCP configuration was changed. Configure the setup command
in the Cloud environment manually if automatic execution is wanted.
No automatic installation in future sessions is claimed.
