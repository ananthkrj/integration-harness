/* eslint-disable */
// schema-sha256: 2d697bf02f61
// AUTO-GENERATED from adapters.reflex.schema_map.ReflexHandoff by core/typegen.py. Do not edit.

export interface ReflexHandoff {
  adapter: "reflex";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `ReflexHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  queued: number;
  held: number;
  needs_attention: number;
  quarantined: number;
  skipped: number;
  retries: number;
  instances: number;
  monthly_budget_usd: string;
}
/**
 * A cutover Reflex accepted but held (or warned on) until a human signs off.
 *
 * This interface was referenced by `ReflexHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  app_id: string;
  action: "create" | "update";
  app_name: string;
  project: string;
  /**
   * Minimum-necessary: owner initials only (no email / phone)
   */
  owner: string;
  legacy_stack: string;
  regions: string;
  vmtype: string;
  data_classification: string;
  cutover_date: string;
  deployment_status: "queued" | "held";
  assignment_group: string;
  deploy_ref: string;
  flags: Flag[];
}
/**
 * This interface was referenced by `ReflexHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code:
    | "SQLITE_NOT_PERSISTENT"
    | "AUTOSCALE_GCP_ONLY"
    | "SECRETS_EXPOSED_IN_EXPORT"
    | "DATA_RESIDENCY_VIOLATION"
    | "SSO_REQUIRED";
  severity: "warning" | "error";
  queue: "data_platform" | "platform_eng" | "security" | "privacy";
  message: string;
}
