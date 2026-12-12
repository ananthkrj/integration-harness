// Syntra -> Slack: encounters reviewed as Suggested or Red go to the billing & coding team's #prebill-review queue
// before submission. Green encounters are ready to submit and only show up in the run digest.
// Typed against types.ts, generated from the Pydantic SyntraHandoff model on the first run.
// Minimum-necessary PHI: patient initials + MRN last 4, DOS, payer and codes. No name, DOB, phone or chart text.
import type { SyntraHandoff, WorkItem, Flag } from "./types.ts";
import { context, divider, header, section, type SlackMessage } from "../../core/ts/slack.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

const CATEGORY_LABEL: Record<Flag["category"], string> = {
  missed_revenue: "Missed revenue",
  compliance: "Compliance",
  denial_risk: "Denial risk",
};

const usd = (s: string) => `$${Number(s).toLocaleString("en-US", { minimumFractionDigits: 2 })}`;
const badge = (s: WorkItem["review_status"]) => (s === "red" ? "🔴 RED" : "🟡 SUGGESTED");

function workItem(item: WorkItem): OutboundMessage<SlackMessage> {
  const cats = [...new Set(item.flags.map((f) => CATEGORY_LABEL[f.category]))].join(", ");
  const verb = item.action === "update" ? "updated" : "new";
  const found = Number(item.est_revenue_usd) > 0 ? ` · +${usd(item.est_revenue_usd)} found` : "";
  const flags = item.flags
    .map((f) => `${f.severity === "red" ? "🔴" : "🟡"} *${f.code}*: ${f.message}\n      ↳ _${f.suggested_edit}_`)
    .join("\n");
  return {
    id: item.id,
    label: `${item.encounter_id} → ${badge(item.review_status)} (${cats})`,
    payload: {
      text: `${item.encounter_id} ${item.review_status.toUpperCase()}: ${item.flags.map((f) => f.code).join(", ")}`,
      blocks: [
        section(`${badge(item.review_status)} *${item.encounter_id}* (${verb}) · ${item.patient}`, [
          `*Payer*\n${item.payer}`,
          `*DOS*\n${item.date_of_service}`,
          `*Charges*\n${usd(item.total_charge_usd)}${found}`,
          `*Category*\n${cats}`,
        ]),
        section(flags),
        context(`\`${item.codes}\` · hold claim until a coder resolves`),
      ],
    },
    preview:
      `${badge(item.review_status)} ${item.encounter_id} (${verb}) · ${item.patient} · ${item.payer} · ` +
      `${usd(item.total_charge_usd)}${found}\n` +
      item.flags.map((f) => `${f.severity === "red" ? "●" : "○"} ${f.code}: ${f.message}\n  → ${f.suggested_edit}`).join("\n"),
  };
}

function digest(h: SyntraHandoff): OutboundMessage<SlackMessage> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run digest → ${h.channel}`,
    payload: {
      text: `Syntra pre-bill review: ${d.synced} encounters, ${d.red} red, ${d.suggested} suggested`,
      blocks: [
        header(`Syntra pre-bill review · ${d.customer}`),
        section(
          `*${d.synced}* encounters reviewed (${d.created} new, ${d.updated} updated) · ${usd(d.total_charges_usd)} charges · ` +
            `*+${usd(d.est_recovered_usd)}* missed revenue found`,
          [
            `*🟢 Green (ready)*\n${d.green}`,
            `*🟡 Suggested*\n${d.suggested}`,
            `*🔴 Red*\n${d.red}`,
            `*Quarantined*\n${d.quarantined}`,
          ],
        ),
        divider,
        context(`run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried`),
      ],
    },
  };
}

const mod: DownstreamModule<SyntraHandoff, SlackMessage> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
