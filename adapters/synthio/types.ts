/* eslint-disable */
// schema-sha256: efb1c61d973b
// AUTO-GENERATED from adapters.synthio.schema_map.SynthioHandoff by core/typegen.py. Do not edit.

export interface SynthioHandoff {
  adapter: "synthio";
  channel: string;
  digest: Digest | null;
  items: WorkItem[];
}
/**
 * This interface was referenced by `SynthioHandoff`'s JSON-Schema
 * via the `definition` "Digest".
 */
export interface Digest {
  run_id: string;
  customer: string;
  synced: number;
  created: number;
  updated: number;
  agent_ready: number;
  needs_review: number;
  quarantined: number;
  skipped: number;
  retries: number;
  territories: number;
}
/**
 * An HCP profile Synthio accepted that needs a data-stewardship decision before agents use it.
 *
 * This interface was referenced by `SynthioHandoff`'s JSON-Schema
 * via the `definition` "WorkItem".
 */
export interface WorkItem {
  id: string;
  npi_last4: string;
  action: "create" | "update";
  /**
   * Business contact display only: initial, surname, credentials
   */
  hcp: string;
  specialty: string;
  state: string;
  territory_id: string;
  synthio_profile_id: string | null;
  flags: Flag[];
}
/**
 * This interface was referenced by `SynthioHandoff`'s JSON-Schema
 * via the `definition` "Flag".
 */
export interface Flag {
  code:
    | "SAMPLE_ELIGIBILITY_BLOCKED"
    | "STATE_GIFT_LAW"
    | "MEDICAL_ONLY_KOL"
    | "EMAIL_CONSENT_OPT_OUT"
    | "TERRITORY_MISALIGNED";
  severity: "warning" | "error";
  queue: "sample_ops" | "compliance" | "consent" | "territory_ops";
  message: string;
}
