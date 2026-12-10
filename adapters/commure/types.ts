/* eslint-disable */
// schema-sha256: 58d31235a163
// AUTO-GENERATED from adapters.commure.schema_map.CommureHandoff by core/typegen.py. Do not edit.

export interface CommureHandoff {
  adapter: "commure";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `CommureHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  ready_to_submit: number;
  needs_attention: number;
  self_pay: number;
  quarantined: number;
  skipped: number;
  retries: number;
  total_charges_usd: string;
}
/**
 * A claim that Commure accepted but needs a human before submission.
 *
 * This interface was referenced by `CommureHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  encounter_id: string;
  action: "create" | "update";
  /**
   * Minimum-necessary PHI: initials + MRN last 4
   */
  patient: string;
  payer: string;
  date_of_service: string;
  total_charge_usd: string;
  claim_ref: string | null;
  flags: Flag[];
}
/**
 * This interface was referenced by `CommureHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code: "PRIOR_AUTH_REQUIRED" | "MODIFIER_25_REVIEW" | "ELIGIBILITY_UNVERIFIED" | "PAYER_UNMAPPED" | "MBI_INVALID";
  severity: "warning" | "error";
  queue: "prior_auth" | "coding" | "eligibility" | "payer_enrollment";
  message: string;
}
