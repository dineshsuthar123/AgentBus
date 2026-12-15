# Syndra terminal workspace

Use a trusted checkout or a wheel whose SHA-256 matches the candidate manifest. Python 3.11–3.14 on Windows and Linux are the target environments. The shell extra supplies FastAPI, Uvicorn, Textual 8.2.8 and Rich 15.0.0. Core CLI installations remain independent of the screen UI. The beta is for supervised evaluation. Hosted hostile-code execution and MCP Tasks are disabled.

## Walkthrough

1. Run `python -m pip install -e ".[shell]"` in the candidate checkout. If you are evaluating a wheel, replace the dot with its file path and omit `-e`. Run `syndra shell --workspace "path to disposable repository"`. Bare `syndra` still prints help. Redirected I/O prints offline installation diagnostics and consumes no commands.
2. Use `about` to verify installation origin, then `trust` to review the canonical directory. A fresh random code confirms each consequential operation. Trust authorizes configuration loading and execution as the current user. Never trust an arbitrary repository. `--trust` opts in at launch. Run `doctor`, `providers`, `tools` and `policy`. For a disposable offline demonstration use `cli quickstart`. It has its own temporary workspace.
3. For a real daemon run, create an empty disposable Git repository with an initial committed README and local Git identity, install pytest in the candidate environment and start the shell there. The default deterministic calculator profile creates fixed fixture files. Press F6, type “Create and verify the deterministic calculator”, and use Tab to focus Review task. Enter inside the composer inserts a line. Read the full request and type the code in the separate field. Escape dismisses. Keep credentials out of task descriptions and commands.
4. Use `timeline`, `tasks`, `scheduler`, `invocations`, `invocation ID`, `usage`, `approvals` and `audit`. A repeated event count describes the retained 80-event window. Read another page with `timeline` or use the audit cursor. Use `approve ID REASON` or `reject ID REASON` only after reviewing the pending resource and revision. A stale decision requires a fresh review.
5. Inspect `changes`, `generated`, `diff [PATH]`, `verification` and `report`. Honor truncation warnings. Inspect the source tree where required. Tracked generated changes still need review. Test outcome, source digest, reviewer decision and delivery are separate. A rejected final review remains terminal. Never assume permission to commit or publish.
6. Use `cancel REASON` to request cooperative cancellation. Check final effects. `detach` and `reconnect` retain the session. Ctrl+Q ends it. Use `runs [SEARCH]`, `more`, `open RUN` and `resume` for authorized recovery. After a lost response, use `resolve`. From a fresh shell on the same workspace, review `attach` for an active daemon or `trust` after it retires. Resolve the original request and inspect retained effects before further work. See [request receipts](reference/local-run-requests.md).
7. Use `trace`, `verify-trace`, `provenance`, `replayability`, `replay` and `compare OTHER`. Archive operations require review. `export-trace NEW_PATH` writes a new, source-free workspace archive. `import-trace PATH` imports without replay. Treat archives as private. `cli support-bundle --help` explains the independent operator bundle command.
8. Run `index-build` or `index-attach`, then `index-status`, `index-verify`, `search QUERY`, `symbol ID`, `dependencies ID`, `dependents ID`, `impact SUBJECT`, `tests-for SUBJECT` and `context-plan TASK`. Refresh changed files with `index-update` and use `index-repair` for inconsistent state.

![Recorded offline run and inspector](terminal/timeline.svg)

## Routing and interaction

`options` prints the effective request template. `options JSON` replaces it with validated fields. Use a complete object such as the following for a trusted local Ollama installation.

```text
options {"provider":"ollama","workflow":"multi","durable":true,"parallel":true,"max_workers":2,"role_models":{"coder":"qwen2.5-coder:7b"},"tool_budget":{"invocations_per_task":12}}
```

Use the [provider guide](guides/providers.md) for initial configuration outside the command field. A provider probe such as `check azure` requires explicit confirmation and may cost money. Azure tasks also require `live_provider_consent`. Keep `commit_changes` and `create_pr` false unless the owner has requested finalization. Multi-agent review and backend eligibility still apply. The role selection in the header is the requested route. Verify actual recorded routing with `provenance`.

![Multiline task composer](terminal/composer.svg)

F2 focuses commands, F5 completes the first match, F8 toggles the inspector and Escape restores focus. Use `--palette-key f3` to change the palette shortcut. `help FILTER` searches the shared catalogue and `history FILTER` searches recent command names without arguments. Use `page NUMBER` for long results. The screen accepts `--theme light`, `--theme mono`, `--no-animation`, `--reduced-motion` and `--no-mouse`. NO_COLOR requests monochrome. Use `--density compact` for a single column or `--plain` for linear output. In linear mode `compose` reads lines through a line containing a single dot. No terminal emulation or shell-language expansion occurs.

![Small terminal and index palette](terminal/compact.svg)

Use `cli COMMAND [ARGS...]` for the listed supervised handoffs, including setup, migrations, benchmarks, worktree cleanup and evaluation. Supply a JSON array of strings after the command for paths with backslashes. These are noninteractive processes with a 15-minute timeout, bounded output and an explicit exit code. The CLI uses its own configuration. Check its workspace and authority. For an interactive operator console use `os` and type `exit` to return. This console is unrestricted and unverified. A daemon already serves the trusted directory. Use `studio` for an authenticated loopback browser exchange and `shutdown` to retire the owned daemon.

## Enterprise and Windows Terminal

Use `syndra shell --profile enterprise --server https://enterprise.example.invalid --tenant example --project staging --environment test` with an actual trusted HTTPS origin. Enter a human credential privately. Use `help org`, `org-actions`, `org-action ID` and `org-receipt ID`. Organization-wide reads and lockdown require particular care. The separate local `enterprise-cli` handoff uses process configuration and operator authority. See [connection security and scope](shell-connections.md).

On Windows, `syndra shell --terminal-profile install` adds a [Windows Terminal fragment](https://learn.microsoft.com/en-us/windows/terminal/json-fragment-extensions) for the current interpreter. Use `update` after moving the environment and `uninstall` to remove the owned fragment. It leaves defaults and execution policy untouched.

The screen uses [Textual workers](https://textual.textualize.io/guide/workers/) for presentation requests. Reproduce the snapshots on Linux with the installed wheel and pytest using `python -I scripts/terminal_screens.py --output docs/terminal`. See the [terminal test contract](terminal-acceptance.md) and [qualification runner](qualification/README.md).
