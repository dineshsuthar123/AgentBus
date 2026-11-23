# Project and environment access

Organization roles determine which operations a member may perform. A resource grant limits where that role applies. A grant with a project and no environment covers every environment in that project, including environments added later. An environment grant covers only its project and environment pair. A member's effective scope is the union of their grants.

An owner can assign grants to developers, approvers, operators, auditors, and viewers. In Studio, open **Organization** and use **Project access** to edit a member's complete grant set. Up to 50 grant entries can be submitted. Duplicate grants collapse, and a project-wide grant covers any narrower grants for that project. A member with one or more grants remains restricted to the project-aware parts of the API. Changing that member to an organization-wide role requires explicitly clearing their grants first.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/members/resource-scopes` | List members with grants and include their complete set under `scopes` |
| PUT | `/v1/members/{member}/resource-scopes` | Replace the complete set using `{"scopes":[{"project":"delivery"},{"project":"research","environment":"test"}]}` |
| PUT | `/v1/members/{member}/resource-scope` | Replace the complete set with the single legacy grant |
| DELETE | Either member path | Clear all grants and restore organization-wide access under the existing role |

`GET /v1/me` and Studio browser session bootstrap return the full set under `resource_scopes`. They retain the legacy `scope` field with the first grant for clients that only understand one grant. Unrestricted member responses omit both fields.

Resource lists and lookups apply the grant pairs before pagination or returning the protected resource. Approvals remain effective only while the live approving member retains the required role and a grant for the action's current project and environment. Scoped developers can inspect or rotate credentials for managed workloads they own within those grants. Issue and revoke require organization-wide authority. SCIM deactivation preserves the configured grant set and revokes credentials and browser sessions. Reactivation requires a new session or credential and resumes the same restrictions. SCIM groups continue to describe directory membership, while owners set resource grants through Project access.

Verify the authorization and migration behavior against the disposable restricted PostgreSQL fixture with `pytest tests/enterprise/test_multi_project_access.py tests/enterprise/test_project_access.py tests/enterprise/test_workload_credentials.py tests/enterprise/test_scim.py`.
