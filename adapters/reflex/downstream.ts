// Reflex -> ServiceNow: every cutover that Reflex Cloud held (or warned on) becomes a change_request for the
// migration CAB, via the Table API: POST /api/now/table/change_request?sysparm_input_display_value=true
// (display values for reference/choice fields such as assignment_group, risk and impact).
// Typed against types.ts, generated from the Pydantic ReflexHandoff model on the first run.
// Minimum-necessary data: owner initials only. No owner email or phone, and no secret values (the harness never
// keeps them). `correlation_id` carries the stable work-item id so a re-delivery can be matched on the ServiceNow side.
import type { ReflexHandoff, WorkItem, Flag } from "./types.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

/** Subset of ServiceNow `change_request` Table API fields (display-value input). */
export interface ChangeRequest {
  short_description: string;
  description: string;
  type: "normal" | "standard";
  category: string;
  risk: "High" | "Moderate" | "Low";
  impact: "1 - High" | "2 - Medium" | "3 - Low";
  assignment_group: string;
  cmdb_ci?: string;
  start_date?: string; // "YYYY-MM-DD HH:mm:ss" (instance TZ)
  end_date?: string;
  justification: string;
  implementation_plan?: string;
  backout_plan?: string;
  correlation_id: string;
}

const QUEUE_LABEL: Record<Flag["queue"], string> = {
  data_platform: "Data Platform",
  platform_eng: "Platform Engineering",
  security: "Information Security",
  privacy: "Privacy & Compliance",
};

function workItem(item: WorkItem): OutboundMessage<ChangeRequest> {
  const held = item.deployment_status === "held";
  const queues = [...new Set(item.flags.map((f) => QUEUE_LABEL[f.queue]))].join(", ");
  const verb = item.action === "update" ? "updated" : "new";
  const sensitive = item.data_classification === "restricted" || item.data_classification === "confidential";
  return {
    id: item.id,
    label: `${item.app_id} ${item.app_name} → ${item.assignment_group}`,
    payload: {
      short_description: `Reflex cutover ${held ? "HELD" : "warning"}: ${item.app_name} (${item.app_id})`,
      description: [
        `${item.app_name} (${verb}) · project ${item.project} · owner ${item.owner}`,
        `${item.legacy_stack} → Reflex Cloud ${item.vmtype} @ ${item.regions} · data: ${item.data_classification}`,
        `Deployment ${item.deploy_ref} is ${item.deployment_status}.`,
        "",
        ...item.flags.map((f) => `[${f.severity.toUpperCase()}] ${f.code}: ${f.message}`),
      ].join("\n"),
      type: "normal",
      category: "Software",
      risk: held ? "High" : "Moderate",
      impact: sensitive ? "2 - Medium" : "3 - Low",
      assignment_group: item.assignment_group,
      cmdb_ci: item.app_id,
      start_date: `${item.cutover_date} 06:00:00`,
      end_date: `${item.cutover_date} 08:00:00`,
      justification: `Wave-1 migration of ${item.app_name} from ${item.legacy_stack} to Reflex Cloud.`,
      implementation_plan: `Resolve: ${item.flags.map((f) => f.code).join(", ")}; then release deployment ${item.deploy_ref}.`,
      backout_plan: `Keep the legacy ${item.legacy_stack} app serving until Reflex health checks pass; repoint DNS back.`,
      correlation_id: item.id,
    },
    preview:
      `change_request · risk ${held ? "High" : "Moderate"} · ${item.assignment_group} · window ${item.cutover_date} 06:00–08:00\n` +
      `${item.app_id} ${item.app_name} (${verb}) · ${item.owner} · ${item.vmtype} @ ${item.regions} · ` +
      `${item.deployment_status.toUpperCase()}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ ${queues} · owner contact withheld`,
  };
}

function digest(h: ReflexHandoff): OutboundMessage<ChangeRequest> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `wave summary → ${h.channel}`,
    payload: {
      short_description: `Reflex Cloud migration wave 1 · ${d.synced} apps · ${d.held} held`,
      description: [
        `${d.customer}: ${d.synced} apps synced to Reflex Cloud (${d.created} new, ${d.updated} updated).`,
        `Queued: ${d.queued} · Held: ${d.held} · Needs attention: ${d.needs_attention} · Quarantined: ${d.quarantined}`,
        `${d.instances} instances · $${Number(d.monthly_budget_usd).toLocaleString("en-US")} / mo budgeted`,
        `run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried`,
      ].join("\n"),
      type: "standard",
      category: "Software",
      risk: d.held ? "Moderate" : "Low",
      impact: "3 - Low",
      assignment_group: "Platform Engineering",
      justification: "Tracking record for the Reflex Cloud internal-tools migration wave.",
      correlation_id: `digest:${d.run_id}`,
    },
  };
}

const mod: DownstreamModule<ReflexHandoff, ChangeRequest> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
