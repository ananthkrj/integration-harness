/* eslint-disable */
// schema-sha256: e7bda1e4db1f
// AUTO-GENERATED from adapters.syntra.schema_map.SyntraHandoff by core/typegen.py. Do not edit.

export interface SyntraHandoff {
  adapter: "syntra";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `SyntraHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  green: number;
  suggested: number;
  red: number;
  quarantined: number;
  skipped: number;
  retries: number;
  total_charges_usd: string;
  est_recovered_usd: string;
}
/**
 * An encounter Syntra reviewed as Suggested or Red: a coder must act before submission.
 *
 * This interface was referenced by `SyntraHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  encounter_id: string;
  action: "create" | "update";
  review_status: "suggested" | "red";
  /**
   * Minimum-necessary PHI: initials + MRN last 4
   */
  patient: string;
  payer: string;
  date_of_service: string;
  codes: string;
  total_charge_usd: string;
  est_revenue_usd: string;
  flags: Flag[];
}
/**
 * This interface was referenced by `SyntraHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code:
    | "LATERALITY_MISMATCH"
    | "GLOBAL_PERIOD_BUNDLED"
    | "MISSED_DRUG_CHARGE"
    | "OCT_BILLED_PER_EYE"
    | "LCD_DX_NOT_SUPPORTED";
  severity: "suggested" | "red";
  category: "missed_revenue" | "compliance" | "denial_risk";
  message: string;
  suggested_edit: string;
}
