// Rational -> Microsoft Teams: every invoice held at a human gate becomes an Adaptive Card in #ap-exceptions,
// addressed to the named reviewer role. Payload is the Teams incoming-webhook message format
// ({ type: "message", attachments: [{ contentType: "application/vnd.microsoft.card.adaptive", content }] }).
// Typed against types.ts, generated from the Pydantic RationalHandoff model on the first run.
// Minimum-necessary data: vendor, invoice, amount, PO/GL. Bank details only as account last 4, and only when the
// bank details changed. Never routing/account numbers, vendor phone numbers or approver emails.
import type { RationalHandoff, WorkItem, Flag } from "./types.ts";
import type { DownstreamModule, OutboundMessage } from "../../core/ts/types.ts";

type TextBlock = { type: "TextBlock"; text: string; weight?: "Bolder"; size?: "Medium" | "Large"; wrap?: boolean;
  color?: "Attention" | "Warning" | "Good" | "Default"; isSubtle?: boolean; spacing?: "Small" | "Medium" };
type FactSet = { type: "FactSet"; facts: { title: string; value: string }[] };
type CardElement = TextBlock | FactSet;

export interface AdaptiveCard {
  $schema: "http://adaptivecards.io/schemas/adaptive-card.json";
  type: "AdaptiveCard";
  version: "1.4";
  body: CardElement[];
}

/** Teams incoming-webhook payload carrying one Adaptive Card. */
export interface TeamsMessage {
  type: "message";
  attachments: { contentType: "application/vnd.microsoft.card.adaptive"; contentUrl: null; content: AdaptiveCard }[];
}

const REVIEWER_LABEL: Record<Flag["reviewer"], string> = {
  ap_manager: "AP Manager",
  controller: "Controller",
  cfo: "CFO",
  treasury: "Treasury",
  tax: "Tax",
};

const money = (amount: string, ccy: string) =>
  `${ccy} ${Number(amount).toLocaleString("en-US", { minimumFractionDigits: 2 })}`;

const card = (body: CardElement[]): TeamsMessage => ({
  type: "message",
  attachments: [{
    contentType: "application/vnd.microsoft.card.adaptive",
    contentUrl: null,
    content: { $schema: "http://adaptivecards.io/schemas/adaptive-card.json", type: "AdaptiveCard", version: "1.4", body },
  }],
});

function workItem(item: WorkItem): OutboundMessage<TeamsMessage> {
  const reviewer = REVIEWER_LABEL[item.named_reviewer];
  const verb = item.action === "update" ? "updated" : "new";
  const usd = item.currency === "USD" ? "" : ` (≈ ${money(item.amount_usd, "USD")})`;
  const facts = [
    { title: "Vendor", value: item.vendor },
    { title: "Amount", value: money(item.amount, item.currency) + usd },
    { title: "Due", value: item.due_date },
    { title: "PO / GL", value: `${item.po_number ?? "non-PO"} / ${item.gl_account}` },
    { title: "Named reviewer", value: reviewer },
    ...(item.remit_account_last4 ? [{ title: "New remit acct", value: `••${item.remit_account_last4}` }] : []),
  ];
  return {
    id: item.id,
    label: `${item.invoice_number} → ${reviewer}`,
    payload: card([
      { type: "TextBlock", size: "Medium", weight: "Bolder", wrap: true,
        text: `${item.payment_hold ? "⛔ Payment hold" : "Exception"}: invoice ${item.invoice_number} (${verb})` },
      { type: "FactSet", facts },
      ...item.flags.map((f): TextBlock => ({
        type: "TextBlock", wrap: true, spacing: "Small", color: f.severity === "error" ? "Attention" : "Warning",
        text: `**${f.code}** · ${f.message}`,
      })),
      { type: "TextBlock", isSubtle: true, wrap: true, text: `Rational ${item.rational_ref} · posting & payment release held at human gate` },
    ]),
    preview:
      `${item.payment_hold ? "PAYMENT HOLD · " : ""}${item.invoice_number} (${verb}) · ${item.vendor} · ` +
      `${money(item.amount, item.currency)}${usd} · due ${item.due_date}\n` +
      item.flags.map((f) => `${f.severity === "error" ? "●" : "○"} ${f.code}: ${f.message}`).join("\n") +
      `\n→ named reviewer: ${reviewer}`,
  };
}

function digest(h: RationalHandoff): OutboundMessage<TeamsMessage> | null {
  const d = h.digest;
  if (!d) return null;
  return {
    id: `digest:${d.run_id}`,
    label: `run digest → ${h.channel}`,
    payload: card([
      { type: "TextBlock", size: "Large", weight: "Bolder", text: `Rational AP intake · ${d.customer}` },
      { type: "TextBlock", wrap: true,
        text: `${d.synced} invoices prepared (${d.created} new, ${d.updated} updated) · ${money(d.total_usd, "USD")}` },
      { type: "FactSet", facts: [
        { title: "Ready for approval", value: String(d.ready_for_approval) },
        { title: "Exceptions", value: String(d.exceptions) },
        { title: "Payment holds", value: `${d.payment_holds} (${money(d.held_usd, "USD")})` },
        { title: "Quarantined", value: String(d.quarantined) },
      ] },
      { type: "TextBlock", isSubtle: true, wrap: true,
        text: `run ${d.run_id} · ${d.skipped} duplicates skipped · ${d.retries} transient errors retried` },
    ]),
  };
}

const mod: DownstreamModule<RationalHandoff, TeamsMessage> = {
  render(h) {
    const d = digest(h);
    return [...(d ? [d] : []), ...h.items.map(workItem)];
  },
};
export const render = mod.render;
