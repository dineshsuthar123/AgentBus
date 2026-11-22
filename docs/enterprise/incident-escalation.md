# Escalate a security alert

An organization-wide owner, administrator, security administrator, or operator can escalate an existing alert. Send `POST /v1/security/alerts/{alert_id}/escalate` with an optional JSON body containing `title` and `assignee_id`. When omitted, the title is derived from the alert rule and the case starts unassigned.

The first request returns HTTP 201. Concurrent requests and later retries return HTTP 200 with the same escalation record and the current case. The alert ID is the idempotency key within its tenant. The winning request sets the initial title and assignment. To change the assignee or case state, use `PATCH /v1/security/incidents/{incident_id}`. An explicit assignee must be enabled and hold an organization-wide responder role at the time of the write.

The response contains `incident` and `escalation`. The escalation record includes the linked IDs, actor, timestamp, audit sequence and digest, and trace ID when available. Organization-wide auditors can also read it from `GET /v1/security/alerts/{alert_id}/escalation`.

## Investigate the linked action

`GET /v1/security/incidents/{incident_id}` includes linked alerts, the latest 250 matching audit entries, and action provenance. Each distinct linked action includes its operation, policy version, fingerprint, decision, execution and verification states, and timestamps. Dispatch trace IDs are drawn from the recorded reconciliation context when present. The escalation trace ID correlates the escalation request separately. Trace IDs are for telemetry correlation, and the audit actor records the authenticated identity.

A manually created case can also link an alert and display its action provenance. The escalation record identifies the case created by the escalation operation.

Case creation, linking, the `security.alert.escalated` audit event, and outbound delivery enqueueing commit together. An enabled SIEM collector receives the normalized event with the incident ID, audit sequence, and digest. [SIEM push delivery](siem-delivery.md)
