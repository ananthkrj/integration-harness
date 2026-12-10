/* eslint-disable */
// schema-sha256: 1e6c340a5bbe
// AUTO-GENERATED from adapters.veritus.schema_map.VeritusHandoff by core/typegen.py. Do not edit.

export interface VeritusHandoff {
  adapter: "veritus";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `VeritusHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  outreach_ready: number;
  on_hold: number;
  restricted: number;
  quarantined: number;
  skipped: number;
  retries: number;
  total_balance_usd: string;
}
/**
 * An account created in Veritus that needs a human decision before any AI outreach.
 *
 * This interface was referenced by `VeritusHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  /**
   * Minimum-necessary: account number last 4 only
   */
  account: string;
  action: "create" | "update";
  /**
   * Initials only; no SSN, DOB, phone or email in Slack
   */
  borrower: string;
  state: string;
  product_type: string;
  total_balance_usd: string;
  veritus_customer_id: string | null;
  outreach: "hold" | "restricted";
  flags: Flag[];
}
/**
 * This interface was referenced by `VeritusHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code: "ATTORNEY_REPRESENTED" | "DISPUTE_OPEN" | "BANKRUPTCY_STAY" | "SMS_OPT_OUT" | "CALL_WINDOW_AMBIGUOUS";
  severity: "warning" | "error";
  queue: "compliance" | "consent" | "dialer_config";
  message: string;
}
