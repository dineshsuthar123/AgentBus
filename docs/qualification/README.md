# Candidate qualification

A campaign qualifies a frozen checkout. The [machine manifest](../../scripts/qualification/campaign.json) lists prerequisites, commands, time limits and profile membership. The output includes every gate, even if only one ran. A zero process exit covers only the selected gates. Use `capabilities.json` for local progress. For release review, [import independent evidence and recompute all three profile decisions](assessment.md). Production promotion remains blocked for all three profiles until the outstanding human and external evidence in [the operating contract](operations.md) is reviewed.

## Maintainer commands

Use a trusted clone, Python 3.11 through 3.14, Git, Node and a dedicated environment with the project development, IDE, MCP, shell and Enterprise dependencies. Install freezegun into that environment for the repository corpus. Build Studio first as in CI. Keep an immutable distribution directory outside the tracked tree. Use the same options and environment on resume. Only one owner should operate each private output directory.

```text
python -m scripts.qualification inventory --output .tmp/capabilities.json
python -m scripts.qualification run --output .tmp/native --gate regressions --gate restore --gate evaluation --gate control --gate corpus
python -m scripts.qualification run --output .tmp/native --resume --gate product --gate rc --gate beta --gate release
python -m scripts.qualification run --output .tmp/distribution --dist dist --gate distribution --gate wheel
python -m scripts.qualification run --output .tmp/delivery --gate provenance
```

Use the last command only after main has the expected push and attestation. It calls the existing branch-bound verifier and includes fresh installation. Supply `--topology` with a public hardware, OS and failure-domain label if the local single-host default is insufficient. Never put credentials in labels, commands, image names or filenames.

Each attempt has a UUID directory, a start record and an atomic JSON result. The campaign index binds these to HEAD, dirty-tree digest, artifact hashes, dependency inventory, Python binary, package origin metadata, platform, terminal, Node version and configuration digest. An unknown terminal version requires manual capture for terminal acceptance. The installed distribution metadata is diagnostic. Commands invoked from this checkout exercise source unless the underlying gate builds or installs its own isolated package. A dirty snapshot is development evidence only.

On interruption, inspect the last started command and stop only its owned fixtures. Resume checks the input identity and completed record digests. Change any candidate input and use a fresh campaign. Retain failed attempts and attach the diagnosis to the release review. An uncertain paid run consumes its reservation. Lab, remote delivery and paid gates never reuse a prior success automatically. These local checksums detect accidental damage. Independent custody still requires the remote delivery and witness checks. Keep raw child outputs, including JUnit, restricted. Share reviewed redacted summaries only.

PASS requires positive evidence. FAIL includes nonzero exits, timeouts, missing cases, wrong identities and malformed data. NOT_RUN means an available gate was omitted. BLOCKED records a prerequisite or an external review. NOT_APPLICABLE is used only outside the declared profile. Manual gates have no executable shortcut. A profile cannot pass through an omitted gate, CLI flag or self-authored approval. The human review must reference the exact candidate and independently retained evidence. Any warning requires an owner and explicit disposition before promotion. A pass in the focused regression group allows no test skips. In the broad platform matrix, POSIX-only process checks require Linux results, Windows code page/handle checks require Windows results, and optional integration skips require the corresponding provisioned job.

## How to read the inventory

The runner captures the real argparse trees before dispatch, reads Enterprise module commands, the shell catalogue and both published OpenAPI contracts, and identifies Studio and VS Code entry points. Each row identifies an operation, its required assertions, permission boundary and profiles. Literal and command-family matches supply candidate test pointers. Only separately recorded executed cases with accepted evidence count toward operation acceptance. The profile result and missing gates are reported separately. An empty list calls for an explicit coverage review. This map is an index into tests and the campaign, not proof that a line ran. Regenerate schemas and verify protocol drift in CI before trusting route inventory. The application version alone cannot identify a wheel.

| Requirement | Authority and implementation | Evidence |
| --- | --- | --- |
| Local task, cancellation, recovery and exact approvals | agentbus/control, agentbus/execution and agentbus/runtime | control checkpoints, restore, regressions and real terminal review |
| CLI, Studio, VS Code, shell and installed extras | agentbus/cli.py, agentbus/shell, studio, extensions/vscode | product, beta, rc, wheel, matrix and terminal |
| Provider, verification, review and replay | agentbus/models, agentbus/evaluation and agentbus/replay | evaluation case outcomes, fault injection, azure and live-quality |
| Enterprise authority and target effects | agentbus/enterprise and protocol/syndra-enterprise-v1.openapi.json | identity, mediation, cells, patroni, kubernetes and production |
| Capacity and service continuity | scripts/enterprise_mixed_load.py and scripts/enterprise_ha_load.py | local stages, external capacity and fleet review |
| Artifact identity and supply chain | scripts/verify_distribution.py and scripts/verify_enterprise_candidate.py | distribution, provenance and assurance |

The [historical implementation matrix](../enterprise-readiness/implementation-matrix.md), [matched performance campaign](../enterprise/production-performance.md) and [HA degradation report](../enterprise-readiness/ha-degradation-continuation.md) retain their original revisions and outcomes. PRs 39 through 42 supersede earlier defects for their tested revisions. The regressions gate rechecks Unicode streams, corrective retry, compact reports and final verification. Only evidence on the candidate supersedes its open gates.

## Reviewed corpus and paid integration

`python -m scripts.qualification.corpus --output .tmp/oracles` runs the same disposable calibration as the corpus gate. The [case definitions](../../scripts/qualification/corpus.py) pin ItsDangerous 2.2.0 and escape-string-regexp 5.0.0 by commit. Their MIT and BSD source licenses, test requirements and package scripts were inspected. No source install, upstream lifecycle script or npm hook runs. Python uses the pinned src tree and a fresh pytest process with plugin autoload disabled. Node runs the independent [oracle](../../scripts/qualification/oracle.mjs). The JavaScript evidence covers type errors, metacharacters, Unicode and line breaks. Full upstream AVA, type checking and lint remain outside that oracle.

Every case gets a clean copy from the existing pinned clone manager. Retain the prompt, expected scope, baseline, targeted counts, full rerun or JS assertions, actual patch and digest. The Python positive case must kill the padding-removal mutant. A negative case deletes an assertion while leaving pytest green and must be rejected. The approval exercise keeps the upstream tree intact under a temporary synthetic parent, because the Python root selects pytest before Maven. The synthetic verifier exercises dispatch count and recovery. It does not grade the project. Oracle calibration and scripted review give no live quality credit.

The [Azure acceptance procedure](azure.md) covers the reviewed transport budget, isolated installed wheel, role routing, offline sizing, private custody, replay limitations and upstream checks. The previous 16,000-token assumption and environment confirmation are retired. Omitted, unverified or unaffordable live cases stay blocked. Keep scripted calibration separate from independent live-quality and security review.
