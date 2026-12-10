// Commure -> Slack: route claims that need a human to the billing ops work queue.
// Typed against types.ts, which is generated from the Pydantic CommureHandoff model.
import type { CommureHandoff, WorkItem, Flag } from "./types.ts";
import { context, divider, header, section, type SlackMessage } from "../../core/ts/slack.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

const QUEUE_LABEL: Record<Flag["queue"], string> = {
  prior_auth: "Prior Auth",
  coding: "Coding",
  eligibility: "Eligibility",
  payer_enrollment: "Payer Enrollment",
};

const usd = (s: string) => `$${Number(s).toLocaleString("en-US", { minimumFractionDigits: 2 })}`;
const icon = (f: Flag) => (f.severity === "error" ? "🔴" : "🟡");

function workItem(item: WorkItem): OutboundMessage<SlackMessage> {
  const queues = [...new Set(item.flags.map((f) => QUEUE_LABEL[f.queue]))].join(", ");
  const flags = item.flags.map((f) => `${icon(f)} *${f.code}*: ${f.message}`).join("\n");
  const verb = item.action === "update" ? "updated" : "new";
  return {
    id: item.id,
    label: `${item.encounter_id} → ${queues} queue`,
    payload: {
      text: `${item.encounter_id}: ${item.flags.map((f) => f.code).join(", ")}`,
      blocks: [
        section(`*${item.encounter_id}* (${verb}) · ${item.patient}`, [
          `*Payer*\n${item.payer}`,
          `*DOS*\n${item.date_of_service}`,
          `*Charges*\n${usd(item.total_charge_usd)}`,
          `*Queue*\n${queues}`,
        ]),
        section(flags),
        context(`Commure claim \`${item.claim_ref ?? "n/a"}\``),
      ],
    },
    preview:
      `${item.encounter_id} (${verb}) · ${item.patient} · ${item.payer} · ${usd(item.total_charge_usd)}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ routed to ${queues} queue · claim ${item.claim_ref ?? "n/a"}`,
  };
}

function digest(h: CommureHandoff): OutboundMessage<SlackMessage> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run digest → ${h.channel}`,
    payload: {
      text: `Commure sync: ${d.synced} encounters, ${d.needs_attention} need attention`,
      blocks: [
        header(`Commure RCM sync · ${d.customer}`),
        section(
          `*${d.synced}* encounters synced (${d.created} new, ${d.updated} updated) · ${usd(d.total_charges_usd)} in charges`,
          [
            `*Ready to submit*\n${d.ready_to_submit}`,
            `*Needs attention*\n${d.needs_attention}`,
            `*Self-pay statements*\n${d.self_pay}`,
            `*Quarantined*\n${d.quarantined}`,
          ],
        ),
        divider,
        context(`run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried`),
      ],
    },
  };
}

const mod: DownstreamModule<CommureHandoff, SlackMessage> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
