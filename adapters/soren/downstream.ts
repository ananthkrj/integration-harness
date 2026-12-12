// Soren -> Clio Manage: each pre-bill line that needs a human becomes a Clio task on its matter, assigned to the
// billing coordinator (Clio API v4 `POST /api/v4/tasks.json`, body `{ data: {...} }`).
// Typed against types.ts, generated from the Pydantic SorenHandoff model on the first run.
// Minimum-necessary data: the narrative is privileged work product and never leaves the review system. Tasks carry
// matter, timekeeper initials + LEDES class, UTBMS codes, amounts and the OCG finding only. No vendor contact data.
import type { SorenHandoff, WorkItem, Flag } from "./types.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

/** Subset of Clio Manage API v4 Task create body. */
export interface ClioTaskRequest {
  data: {
    name: string;
    description: string;
    priority: "High" | "Normal" | "Low";
    due_at: string; // ISO date
    assignee: { id: number; type: "User" };
    matter?: { id: number };
  };
}

const QUEUE_LABEL: Record<Flag["queue"], string> = {
  rate_review: "Rate review",
  narrative_edit: "Narrative edit",
  timekeeper_followup: "Timekeeper follow-up",
  write_off: "Write-off approval",
  matter_setup: "Matter setup",
};

const usd = (s: string) => {
  const n = Number(s);
  return `${n < 0 ? "-" : ""}$${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2 })}`;
};

function workItem(item: WorkItem, assignee: number): OutboundMessage<ClioTaskRequest> {
  const queues = [...new Set(item.flags.map((f) => QUEUE_LABEL[f.queue]))].join(", ");
  const blocking = item.flags.some((f) => f.severity === "error");
  const verb = item.action === "update" ? "updated" : "new";
  const adj = Number(item.suggested_adjustment_usd) !== 0 ? ` · suggested ${usd(item.suggested_adjustment_usd)}` : "";
  const description = [
    `${item.entry_id} (${verb}) · ${item.client} · matter ${item.matter}`,
    `${item.timekeeper} · ${item.work_date} · UTBMS ${item.utbms} · ${usd(item.line_total_usd)}${adj}`,
    "",
    ...item.flags.map((f) => `[${f.severity.toUpperCase()}] ${f.code}: ${f.message}`),
    "",
    `Queue: ${queues} · Soren review ${item.review_ref}`,
    ...(item.clio_matter_id === null ? ["Matter not in Clio yet: task is unlinked until the matter is opened."] : []),
  ].join("\n");
  return {
    id: item.id,
    label: `${item.entry_id} → ${queues}`,
    payload: {
      data: {
        name: `Pre-bill ${item.entry_id}: ${item.flags.map((f) => f.code).join(", ")}`,
        description,
        priority: blocking ? "High" : "Normal",
        due_at: item.due_date,
        assignee: { id: assignee, type: "User" },
        ...(item.clio_matter_id !== null ? { matter: { id: item.clio_matter_id } } : {}),
      },
    },
    preview:
      `Clio task · ${blocking ? "High" : "Normal"} · due ${item.due_date} · ` +
      (item.clio_matter_id !== null ? `matter #${item.clio_matter_id}` : "no Clio matter") +
      `\n${item.entry_id} (${verb}) · ${item.matter} · ${item.timekeeper} · ${item.utbms} · ` +
      `${usd(item.line_total_usd)}${adj}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ ${queues} · narrative withheld (privileged)`,
  };
}

function digest(h: SorenHandoff): OutboundMessage<ClioTaskRequest> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run summary → ${h.channel}`,
    payload: {
      data: {
        name: `Pre-bill review sync · ${d.period} · ${d.needs_review} lines need review`,
        description: [
          `${d.customer}: ${d.synced} pre-bill lines synced (${d.created} new, ${d.updated} updated), ` +
            `${usd(d.total_billed_usd)} billed.`,
          `Clean: ${d.clean} · Needs review: ${d.needs_review} · Quarantined: ${d.quarantined}`,
          `Suggested OCG adjustments: ${usd(d.suggested_adjustments_usd)}`,
          `run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried`,
        ].join("\n"),
        priority: "Low",
        due_at: h.items[0]?.due_date ?? new Date().toISOString().slice(0, 10),
        assignee: { id: h.billing_user_id, type: "User" },
      },
    },
  };
}

const mod: DownstreamModule<SorenHandoff, ClioTaskRequest> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map((i) => workItem(i, h.billing_user_id))];
  },
};
export const render = mod.render;
