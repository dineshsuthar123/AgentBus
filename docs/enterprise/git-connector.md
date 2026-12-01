# Verified Git ref advances

The local preview can advance an existing reviewed branch in an operator-owned bare SHA-256 repository. It executes the fixed operation `git.ref.advance` with an exact old commit and a reviewed new commit that descends from it. The caller supplies neither a repository path nor a Git command. The connector shares the existing approval, dispatch-permit, outbox and receipt flow.

## Configure the preview

Create the disposable repository with `git init --bare --object-format=sha256 --ref-format=reftable`. Load the reviewed commits and initialize the allowed branch before starting the target. Use a Git version that recognizes both repository formats. Put the repository and trusted Git executable under operator control and restrict direct writes to the repository. Run the target on the API host with independently provisioned `SYNDRA_GIT_TARGET_WRITER` and `SYNDRA_GIT_TARGET_OBSERVER` secrets.

```powershell
python -m agentbus.enterprise.git_effect_target --repository C:/fixtures/owned.git --repository-id preview-repo --branch main --port 19865
```

The target binds numeric loopback and exposes a narrow PATCH endpoint for the writer and a separate GET endpoint for the observer. The observer credential cannot send a ref update. Protect loopback access through the host boundary and provision both secrets through the operator's secret store. The API and its reconciliation worker load the same connector profile. Use the writer secret only for execution and the observer secret for independent reads.

```json
[
  {
    "kind": "git_ref",
    "tenant": "preview",
    "name": "release-refs",
    "revision": "1",
    "origin": "http://127.0.0.1:19865",
    "repository_id": "preview-repo",
    "branches": ["main"],
    "writer_credential_env": "SYNDRA_PREVIEW_GIT_WRITER",
    "observer_credential_env": "SYNDRA_PREVIEW_GIT_OBSERVER"
  }
]
```

The resource for this profile is `git-ref:release-refs:main`. The action arguments `expected_old_oid` and `new_oid` are exactly 64 lower-case hexadecimal digits representing distinct, nonzero Git object IDs. Grant a narrowly scoped policy with explicit independent approval stages for the operation and resource. Submit through the normal actions API and execute after approval. The same operation can be bound to the existing verified-action workflow step.

## Verification and recovery

The target checks fast-forward ancestry and then uses a reftable transaction to compare and update the branch and create two immutable, operation-keyed references. One points to the canonical record blob and the other retains the observed commit. If it observes a different current commit, the target can instead verify that ref and record a terminal conflict through the same transaction protocol. The create-only reference checks prevent replay even if a separate operator later moves the branch back. The operation evidence records the old and new commit IDs and repository identity. [Git update-ref](https://git-scm.com/docs/git-update-ref) · [Reftable update transactions](https://git-scm.com/docs/reftable#_update_transactions)

The control plane disregards the PATCH response as evidence. Its read identity resolves the operation record and retained commit, verifies the blob identity and exact action inputs, and issues `VERIFIED_SUCCESS` or `CONFLICT` only with matching evidence. A missing or inconsistent record stays pending and eventually needs operator review. A matching live ref by itself supplies no attribution. The independent proof describes the historical operation and remains valid if another authorized action subsequently advances the branch. Recovery uses observation only, including after a process exits after committing the Git transaction.

This profile covers local preview on an operator-owned repository configured with the reftable backend. Preserve the reserved `refs/syndra/effects` namespace and review it independently when investigating the repository. GitHub, Kubernetes, cross-host deployment, administrative modification of the target's refs, and storage power-loss recovery require separate qualification. [Disposable integration tests](../../tests/enterprise/test_git_effect.py)
