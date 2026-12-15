# Independent qualification evidence v1

Use a clean checkout of the delivered commit, the original immutable distribution directory, and a private campaign directory with one trusted operator. Install the development and Enterprise extras. This maintainer tool verifies scoped signatures offline. It does not grant deployment authority or run any attachment.

## Establish scope

Run the [existing commands](README.md) with `--dist DIST` on each invocation. The root campaign records the candidate, full Git tree, configuration and wheel, sdist and VSIX digests. For a gate needing a separate execution, use `--output CAMPAIGN/executions/GATE --gate GATE` with the same distribution. Start with the root campaign before creating these directories. Use a single dedicated directory per separately authorized paid gate and for lab or delivery attempts that cannot be reused on resume. Do not run that gate in the root as well. Never copy results between candidates or remove a failed attempt.

The following commands use `native/terminal`. Repeat for each applicable external gate in [campaign.json](../../scripts/qualification/campaign.json). Substitute actual local paths. Do not place policy, incoming data or review files inside the checkout, campaign or distribution.

```text
python -m scripts.qualification evidence schema
python -m scripts.qualification evidence contract --output CAMPAIGN --dist DIST --profile native --gate terminal
```

The schema command prints four JSON Schema documents, one per line, for Evidence, Observation, Review and Policy. The second command prints the exact contract to include in Evidence. The checked-out [case catalogue](../../scripts/qualification/external.py) fixes the cells and assertions. The installed matrix requires all 16 Windows/Linux, CPython 3.11 through 3.14 and UTF-8 mode combinations. Consult the [terminal procedure](../terminal-acceptance.md), [operations](operations.md) and [security review](security.md) for the actual workloads. A scripted rehearsal cannot establish human review or assistive technology use.

For assurance, the contract also binds the full root and separate execution indexes, including first failures. A subsequent rerun invalidates that review. Inspect all underlying attempts, warnings, executable records and provenance before reviewing the digest. Every operation in the profile has versioned requirements in [requirements.py](../../scripts/qualification/requirements.py). Operation IDs are stable across revisions for the same namespace and public interface. Check each required assertion against a distinct recorded case, including independent target observations where indicated. Treat a command family with no direct action as a routing and help contract. Do not credit a literal test pointer, a related operation, a passing workflow or an aggregate test count as an execution.

## Trust and custody

The organization's release custodian supplies Policy over an authenticated channel under separate access controls. Bind `campaign_sha256` to `campaign.json`'s identity. Use a private read-only policy outside the checkout, distribution, incoming directories and campaign. Never accept a key delivered by a producer alongside evidence. Restrict the trusted console, operating-system owner, policy location, Python environment and UTC clock. Do not run with concurrent writers. The CLI cannot authenticate the operator who supplies the trust root.

* Register each producer and independent reviewer by a distinct organizational principal ID and raw 32-byte Ed25519 public key in lowercase hex. Set role, exact `profile/gate` scopes and revocation state. Verify real people, key provenance, organizational independence and segregation from the implementation team outside this tool. Never reuse a key or issue an alias to satisfy independence.
* Pin `configurations[scope]` to the reviewed map of cell IDs to configuration digests. Include OS, software versions, resource envelope, identity mapping, enabled features and procedure inputs in the retained configuration. For CI-backed evidence, independently read back the main push, repository and app IDs, workflow path, commit, run and attempt, job inventory and artifacts. Pin that exact tuple in `ci[scope]`. The matrix requires CI. The importer compares these pins offline and makes no GitHub requests.
* Set `max_age_days` from 1 through 90. Retain earlier keys with `revoked` set after rotation. Store the latest verified chain heads in `heads` under separate custody. Initially use an empty map. Reconcile every new entry against the previously archived ledger and update the trusted head before relying on reassessment. Retain prior policies and heads in write-protected storage. Local exclusive writes and digests alone cannot detect coordinated rollback of both policy and data.

## Produce and import

Prepare a flat incoming directory containing only `evidence.json` and one `CELL.json` per expected cell. Each file is a single UTF-8 JSON object up to 512,000 bytes. The combined canonical receipt can occupy at most 2,000,000 bytes. Use ordinary private files. Archives, paths from data, links, executable formats, unknown fields, repeated keys, floating-point numbers, external references and free-form logs are excluded. Staging copies only validated inert data. Sensitive labels are rejected on a best-effort basis. Inspect all labels and filenames for secrets before receipt.

For each Observation use the exact cell, a public software version slug, configuration digest and an outcome for every expected case. PASS and FAIL require positive execution counts and a SHA-256 reference to the exact retained case record. For BLOCKED and NOT_RUN give zero executions. Use null if no record exists. Keep sensitive primary logs and reviewer reasoning in independent protected custody. The reviewer must retrieve, hash and inspect those records before acceptance. The importer verifies the linked cell files itself, without fetching private primary logs. Deny acceptance if any required primary record cannot be checked.

Include the contract, producer, UTC start and finish to whole seconds, exact attachment hashes over file bytes keyed by cell, CI tuple or null, and predecessor evidence digest in Evidence. The predecessor is null for the first observation. Sign canonical JSON without the `signature` member using the organization's [Ed25519 signing service](https://cryptography.io/en/51.0.1/hazmat/primitives/asymmetric/ed25519/). Use the same encoding for Review. The [wire implementation](../../scripts/qualification/external.py) uses [strict validation](https://docs.pydantic.dev/latest/concepts/strict_mode/).

```python
from scripts.qualification.external import canonical, digest

message = canonical(unsigned_document)
signature = authorized_signer.sign(message)
document = {**unsigned_document, "signature": signature.hex()}
document_digest = digest(canonical(document))
```

Use sorted JSON keys, ASCII escapes and compact separators. Hash the complete canonical signed document. The signature binds the version and scope along with every other unsigned field. Keep signing keys outside the importer. The [negative and end-to-end tests](../../tests/test_qualification_assessment.py) demonstrate the encoding with ephemeral, unauthorized test identities.

```text
python -m scripts.qualification evidence receive --output CAMPAIGN --dist DIST --profile native --gate terminal --packet INCOMING
python -m scripts.qualification evidence verify --output CAMPAIGN --dist DIST --profile native --gate terminal --policy POLICY --receipt DIGEST
python -m scripts.qualification evidence review --output CAMPAIGN --dist DIST --profile native --gate terminal --policy POLICY --decision DECISION
python -m scripts.qualification evidence assess --output CAMPAIGN --dist DIST --policy POLICY
```

1. Receipt validates structure, contract, complete case inventory and attachments. Retain the returned evidence digest. Receipt conveys no trust.
2. Verification reopens the receipt, checks the producer signature, scope, freshness, configuration and CI pins and appends a sequential entry. Retain the returned head.
3. Review requires a separate signed Review with the exact evidence digest, scope, reviewer ID, decision, UTC decision time, expiry, retained rationale digest and `supersedes` equal to `last_review` or null initially. ACCEPT requires all observed cases to pass. REJECT records a failure. REVOKE withdraws a decision. A new acceptance after rejection or revocation requires new signed evidence naming its predecessor. Retain all receipts and decisions. Stop after a torn write and recover from the independent copy before any further append.
4. After independent checkpoint readback, reassess against the current policy. A missing receipt, mismatched tip, expired evidence or revoked authority blocks approval. An older pass never reappears automatically. The report under `assessments` separates applicability, observed executions, operation acceptance and three profile outcomes. The process exits 1 if any profile is unready and 2 on invalid inputs. Each inapplicable gate records its manifest rationale independently from its execution state. The original campaign and failures remain intact.
