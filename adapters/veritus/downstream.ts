// Veritus -> Slack: accounts that must not (or may only partly) enter AI outreach go to #collections-ops.
// Typed against types.ts, generated from the Pydantic VeritusHandoff model on the first run.
// Minimum-necessary data: initials, account last 4, state, balance. Never SSN, DOB, phone or email.
import type { VeritusHandoff, WorkItem, Flag } from "./types.ts";
import { context, divider, header, section, type SlackMessage } from "../../core/ts/slack.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

const QUEUE_LABEL: Record<Flag["queue"], string> = {
  compliance: "Compliance",
  consent: "Consent",
  dialer_config: "Dialer Config",
};

const usd = (s: string) => `$${Number(s).toLocaleString("en-US", { minimumFractionDigits: 2 })}`;
const icon = (f: Flag) => (f.severity === "error" ? "🔴" : "🟡");
const outreachLabel = (o: WorkItem["outreach"]) => (o === "hold" ? "HOLD: no AI outreach" : "RESTRICTED outreach");

function workItem(item: WorkItem): OutboundMessage<SlackMessage> {
  const queues = [...new Set(item.flags.map((f) => QUEUE_LABEL[f.queue]))].join(", ");
  const verb = item.action === "update" ? "updated" : "new";
  return {
    id: item.id,
    label: `acct ${item.account} → ${queues} queue`,
    payload: {
      text: `Account ${item.account}: ${item.flags.map((f) => f.code).join(", ")}`,
      blocks: [
        section(`*Account ${item.account}* (${verb}) · ${item.borrower} · *${outreachLabel(item.outreach)}*`, [
          `*Product*\n${item.product_type}`,
          `*State*\n${item.state}`,
          `*Balance*\n${usd(item.total_balance_usd)}`,
          `*Queue*\n${queues}`,
        ]),
        section(item.flags.map((f) => `${icon(f)} *${f.code}*: ${f.message}`).join("\n")),
        context(`Veritus customer \`${item.veritus_customer_id ?? "n/a"}\``),
      ],
    },
    preview:
      `Account ${item.account} (${verb}) · ${item.borrower} · ${item.product_type} · ${item.state} · ` +
      `${usd(item.total_balance_usd)}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ ${outreachLabel(item.outreach)} · routed to ${queues} queue`,
  };
}

function digest(h: VeritusHandoff): OutboundMessage<SlackMessage> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run digest → ${h.channel}`,
    payload: {
      text: `Veritus onboarding: ${d.synced} accounts synced, ${d.on_hold} on hold`,
      blocks: [
        header(`Veritus onboarding · ${d.customer}`),
        section(
          `*${d.synced}* accounts synced (${d.created} new, ${d.updated} updated) · ${usd(d.total_balance_usd)} in balances`,
          [
            `*Outreach ready*\n${d.outreach_ready}`,
            `*On hold*\n${d.on_hold}`,
            `*Restricted*\n${d.restricted}`,
            `*Quarantined*\n${d.quarantined}`,
          ],
        ),
        divider,
        context(`run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried`),
      ],
    },
  };
}

const mod: DownstreamModule<VeritusHandoff, SlackMessage> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
