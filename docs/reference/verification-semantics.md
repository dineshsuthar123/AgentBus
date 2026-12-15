# What counts as completed verification

Syndra separates process execution, test evidence, candidate review and release
acceptance. A zero exit alone cannot establish that a test ran. The same
interpretation applies to direct verification, managed execution and persisted
managed results reused after restart.

| Observed evidence | Verifier outcome |
| --- | --- |
| Successful command with a recognized matching summary, at least one ordinary pass and no failures or errors | `passed` |
| Only skips, expected failures or a mixture of those | `skipped` |
| Zero tests, only unexpected passes, only deselections, collection only, truncated streams, unknown format or missing evidence | `unavailable` |
| Nonzero exit, failed execution or reported failures or errors | `failed` |

Only `passed` satisfies a required verification gate. For example, a mixed
suite can have one pass and a skip. Release qualification must still account
for every required case independently. A skipped required case cannot be
made successful by the aggregate count.

The parser recognizes the final timed pytest summary, Python unittest's
`Ran ...` and `OK` stderr footer, Maven Surefire aggregate counts across modules (including warning and error summaries), the Node
test runner's TAP or spec totals and Cargo's standard test result lines.
It binds the format to the executable and arguments. Collection or listing
flags are ineligible even with a positive-looking footer. Opaque scripts,
quiet Maven builds emitting only `BUILD SUCCESS`, pytest runs suppressing
summaries, and Gradle or Go outputs lacking a supported summary remain
unavailable. Select a command emitting a supported summary before starting
a fresh verification. The verifier never silently changes an approved command
to obtain more output.

The persisted tool result retains bounded numeric counts, their format,
process success, exit, truncation flags and result digests. Final review
checks that the task's proof agrees with the stored invocation and count
facts and that the source still matches. Missing evidence blocks reuse.
The review proof omits captured streams. A matching summary establishes
runner-reported progress only. Independently validate that tests cover the
task, were actually collected and were not weakened.

Run `python -m scripts.runner_acceptance --output runner-evidence.json` with Node, Cargo, Maven and a JDK. The disposable projects cover zero tests, skipped suites, actual assertion failures, positive mixed suites and refusal of truncated captures. The Maven fixture requires access to the declared JUnit and Maven plugins, or a populated local cache. It separates aggregate counts from per-class timing lines. The Cargo workspace uses no dependencies. Process failures always take precedence over any footer.
