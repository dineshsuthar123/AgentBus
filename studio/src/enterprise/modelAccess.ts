import { resourceScopes, type Principal } from "./client";

export const modelAdminReadRoles = ["owner", "admin", "security_admin", "policy_admin", "auditor"];
export const modelReconcileRoles = ["owner", "security_admin"];

export function canViewModelGovernance(principal: Principal) {
  return resourceScopes(principal).length === 0 &&
    (modelAdminReadRoles.includes(principal.role) ||
      (principal.role === "service_agent" && Boolean(principal.agent_id)));
}
