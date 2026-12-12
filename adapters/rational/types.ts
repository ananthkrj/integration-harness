/* eslint-disable */
// schema-sha256: 282f181fe522
// AUTO-GENERATED from adapters.rational.schema_map.RationalHandoff by core/typegen.py. Do not edit.

export interface RationalHandoff {
  adapter: "rational";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `RationalHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  ready_for_approval: number;
  exceptions: number;
  payment_holds: number;
  quarantined: number;
  skipped: number;
  retries: number;
  total_usd: string;
  held_usd: string;
}
/**
 * An invoice Rational prepared but that is held at a human gate with an exception.
 *
 * This interface was referenced by `RationalHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  invoice: string;
  action: "create" | "update";
  vendor: string;
  invoice_number: string;
  amount: string;
  currency: string;
  amount_usd: string;
  due_date: string;
  po_number: string | null;
  gl_account: string;
  named_reviewer: "ap_manager" | "controller" | "cfo" | "treasury" | "tax";
  payment_hold: boolean;
  /**
   * Minimum-necessary: last 4 only, and only for bank changes
   */
  remit_account_last4: string | null;
  rational_ref: string;
  flags: Flag[];
}
/**
 * This interface was referenced by `RationalHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code:
    | "THREE_WAY_MATCH_VARIANCE"
    | "BANK_DETAILS_CHANGED"
    | "APPROVAL_LIMIT_EXCEEDED"
    | "NON_PO_OVER_THRESHOLD"
    | "W9_MISSING_BACKUP_WITHHOLDING"
    | "PO_NOT_FOUND";
  severity: "warning" | "error";
  reviewer: "ap_manager" | "controller" | "cfo" | "treasury" | "tax";
  message: string;
}
