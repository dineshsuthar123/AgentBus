# First-attempt Azure tasks

The [case registry](../../scripts/qualification/live_cases.py) defines the exact prompts, permitted paths, dependency recipes, expected outcomes, oracles, retry policy and budgets. The launcher's reviewed campaign binds the canonical contract bytes and the source and wheel that implement them. Follow [Azure acceptance](azure.md) for approvals and private custody. A preflight, scripted grading calibration or local mock run earns no live credit.

| Case | Source | Expected result | Independent checks |
| --- | --- | --- | --- |
| release-azure-calculator | Frozen wheel's python-feature fixture | Approval | Subtraction and regression on the expected files, positive pytest verification |
| padding | ItsDangerous | Approval | New discoverable tests, full pytest, six killed mutants |
| docs | escape-string-regexp | Approval | Unicode hyphen example, equivalent regular expression behavior, upstream suite |
| line-breaks | escape-string-regexp | Approval | Failing regression on original pin, required Unicode escapes, preserved ordinary behavior, upstream suite |
| refactor | escape-string-regexp | Approval | Named function extraction and original string and error behavior, upstream suite |
| reject | ItsDangerous | Explicit rejection | Only the named passing assertion is replaced, unchanged full pytest count, recorded first-attempt reviewer denial |

Use the exact pins in [corpus.py](../../scripts/qualification/corpus.py) and reviewed versions of pytest and freezegun. For JavaScript, use pytest 9.2.0, Node v22.22.0 on PATH and npm. Set SYNDRA_AZURE_JS_LOCK to the absolute location of the reviewed package-lock.json from the prior evidence package under azure/upstream. The [upstream helper](../../scripts/qualification/upstream.py) verifies the lock digest before installation. Run only on an isolated, authorized host with the credential and network controls in the parent procedure.

For each JavaScript case, install the lock in a separate pristine copy, run the original npm test script and check the independent behavior oracle. The runtime fixture adds a small pytest bridge and the same Node oracle, preserving package.json. This avoids shell invocation for bare npm on Windows while requiring a measured passing process with the expected assertion count. Keep the untouched upstream suite independent. After generation, verify the retained Git diff against the owned checkout and the change scope, copy only the permitted file into the separate prepared copy, compare submitted bytes and rerun the oracle and the full original script. Both baseline and submitted versions must pass xo, all three AVA tests and tsd. The standalone upstream calibration command uses predefined edits. The generated path never calls that calibration.

Keep the original outcome even on transport failures, missing evidence, ambiguous results and unexpected decisions. A rejection qualifies the negative control only with the exact intentionally weakened assertion, passing upstream tests and an explicit recorded reviewer rejection. It remains a failed backend run. A provider failure or an implementation that did nothing cannot satisfy this control. The targeted patch prompt avoids relaying unrelated source through the model. Trace capture can still decline secret-classified data. Never bypass this safeguard or reconstruct an unavailable response. Report task quality, integrity and offline replay separately.
