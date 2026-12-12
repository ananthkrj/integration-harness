/* eslint-disable */
// schema-sha256: 6849e4bded77
// AUTO-GENERATED from adapters.soren.schema_map.SorenHandoff by core/typegen.py. Do not edit.

export interface SorenHandoff {
  adapter: "soren";
  channel: string;
  billing_user_id: number;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `SorenHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  period: string;
  synced: number;
  created: number;
  updated: number;
  clean: number;
  needs_review: number;
  quarantined: number;
  skipped: number;
  retries: number;
  total_billed_usd: string;
  suggested_adjustments_usd: string;
}
/**
 * A pre-bill line Soren's review accepted but a billing reviewer must resolve before invoicing.
 *
 * This interface was referenced by `SorenHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  entry_id: string;
  action: "create" | "update";
  matter: string;
  clio_matter_id: number | null;
  client: string;
  timekeeper: string;
  work_date: string;
  utbms: string;
  line_total_usd: string;
  suggested_adjustment_usd: string;
  review_ref: string;
  due_date: string;
  flags: Flag[];
}
/**
 * This interface was referenced by `SorenHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code:
    | "RATE_ABOVE_APPROVED"
    | "BLOCK_BILLING"
    | "BILLING_INCREMENT"
    | "CLERICAL_TASK"
    | "EXPENSE_NOT_REIMBURSABLE"
    | "MATTER_NOT_IN_CLIO"
    | "NO_OCG_ON_FILE";
  severity: "warning" | "error";
  queue: "rate_review" | "narrative_edit" | "timekeeper_followup" | "write_off" | "matter_setup";
  message: string;
}
