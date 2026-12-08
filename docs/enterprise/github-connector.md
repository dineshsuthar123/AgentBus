# Verified GitHub text commits

The GitHub profile `github.branch.commit_text` creates a single reviewed commit on one configured branch. Approval binds the expected branch head and up to 2 KiB of exact UTF-8 content. The operator selects the repository, branch and one top-level regular `.txt` file. The caller supplies neither a path nor a GraphQL operation.

## Configure the reviewed operation

The operator configures distinct GitHub identities with access to the one repository. The observer needs read access to repository metadata and contents. The writer needs permission to commit to the reviewed branch. Existing repository rules apply. Account for any repository automation triggered by the commit when reviewing deployment scope. [GitHub GraphQL authentication](https://docs.github.com/en/graphql/guides/forming-calls-with-graphql#authenticating-with-graphql)

```json
[
  {
    "kind": "github_commit",
    "tenant": "preview",
    "name": "reviewed-github",
    "revision": "1",
    "origin": "https://api.github.com",
    "owner": "example",
    "repository": "owned-preview",
    "repository_id": 123456,
    "branch": "main",
    "branch_node_id": "REPLACE_WITH_THE_REVIEWED_REF_NODE_ID",
    "file": "reviews.txt",
    "writer_credential_env": "SYNDRA_PREVIEW_GITHUB_WRITER",
    "observer_credential_env": "SYNDRA_PREVIEW_GITHUB_OBSERVER"
  }
]
```

Obtain the numeric repository ID and exact reference node ID through the read identity. Review the resource `github:reviewed-github:main` and the argument fields `expected_head_oid` and `content`. The catalog accepts GitHub's hosted API and numeric loopback HTTP for preview fixtures. Named branch and file configuration fit a single reviewed operation and remain pinned by the profile digest. [GitHub reference objects](https://docs.github.com/en/rest/git/refs#get-a-reference)

## Commit and independent verification

After consuming the single-use permit, the adapter reads the repository and reference through the observer credential. A stale head settles a conflict without mutation. An existing reviewed file must be a regular nonexecutable blob. The writer calls `createCommitOnBranch` once with the configured reference node ID, `expectedHeadOid`, the reviewed content and a commit message binding the operation ID and approval fingerprint. [GitHub commit mutation](https://docs.github.com/en/graphql/reference/commits#createcommitonbranch) · [Branch and file inputs](https://docs.github.com/en/graphql/reference/git#committablebranch)

The observer disregards the mutation response. It walks up to eight first-parent commits from the independently read branch head, matches the operation message and exact parent, compares both complete root trees, and reads the reviewed blob bytes. The history proof describes the committed update at that observed branch snapshot. A matching commit with an incorrect file or tree produces a partial outcome. Missing history, rewritten branches, malformed responses and unavailable complete trees leave uncertainty. Recovery reads the provider and never resends the mutation. [GitHub commit objects](https://docs.github.com/en/rest/git/commits#get-a-commit-object) · [GitHub trees](https://docs.github.com/en/rest/git/trees#get-a-tree) · [GitHub blobs](https://docs.github.com/en/rest/git/blobs#get-a-blob)

The profile reads at most 256 root tree entries, bounds each response at 64 KiB and uses GitHub REST API version `2026-03-10`. Qualification covers an owned local TCP contract fixture with separate synthetic credentials and restricted PostgreSQL. Hosted credentials, branch rules, and organization-specific automation have not been qualified. [REST versioning](https://docs.github.com/en/rest/about-the-rest-api/api-versions) · [Owned fixture tests](../../tests/enterprise/test_github_effect.py)
