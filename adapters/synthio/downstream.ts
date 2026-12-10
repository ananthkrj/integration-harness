// Synthio -> Slack: HCP profiles that need a data-stewardship decision before Jarvis/Ather act on them.
// Typed against types.ts, generated from the Pydantic SynthioHandoff model on the first run.
import type { SynthioHandoff, WorkItem, Flag } from "./types.ts";
import { context, divider, header, section, type SlackMessage } from "../../core/ts/slack.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

const QUEUE_LABEL: Record<Flag["queue"], string> = {
  sample_ops: "Sample Ops",
  compliance: "Compliance",
  consent: "Consent",
  territory_ops: "Territory Ops",
};

const icon = (f: Flag) => (f.severity === "error" ? "🔴" : "🟡");

function workItem(item: WorkItem): OutboundMessage<SlackMessage> {
  const queues = [...new Set(item.flags.map((f) => QUEUE_LABEL[f.queue]))].join(", ");
  const verb = item.action === "update" ? "updated" : "new";
  return {
    id: item.id,
    label: `NPI ${item.npi_last4} → ${queues} queue`,
    payload: {
      text: `${item.hcp}: ${item.flags.map((f) => f.code).join(", ")}`,
      blocks: [
        section(`*${item.hcp}* (${verb}) · NPI ${item.npi_last4}`, [
          `*Specialty*\n${item.specialty}`,
          `*State*\n${item.state}`,
          `*Territory*\n${item.territory_id}`,
          `*Queue*\n${queues}`,
        ]),
        section(item.flags.map((f) => `${icon(f)} *${f.code}*: ${f.message}`).join("\n")),
        context(`Synthio profile \`${item.synthio_profile_id ?? "n/a"}\` · agents use this profile once cleared`),
      ],
    },
    preview:
      `${item.hcp} (${verb}) · NPI ${item.npi_last4} · ${item.specialty} · ${item.state} · ${item.territory_id}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ routed to ${queues} queue · profile ${item.synthio_profile_id ?? "n/a"}`,
  };
}

function digest(h: SynthioHandoff): OutboundMessage<SlackMessage> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run digest → ${h.channel}`,
    payload: {
      text: `Synthio HCP onboarding: ${d.synced} profiles synced, ${d.needs_review} need review`,
      blocks: [
        header(`Synthio HCP onboarding · ${d.customer}`),
        section(`*${d.synced}* HCP profiles synced (${d.created} new, ${d.updated} updated) across ${d.territories} territories`, [
          `*Agent-ready*\n${d.agent_ready}`,
          `*Needs review*\n${d.needs_review}`,
          `*Quarantined*\n${d.quarantined}`,
          `*Duplicates skipped*\n${d.skipped}`,
        ]),
        divider,
        context(`run ${d.run_id} · ${d.retries} transient errors retried`),
      ],
    },
  };
}

const mod: DownstreamModule<SynthioHandoff, SlackMessage> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
