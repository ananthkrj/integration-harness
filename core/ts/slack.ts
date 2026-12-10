// Minimal, strictly-typed subset of Slack Block Kit used by downstream adapters.
export type TextObject = { type: "mrkdwn" | "plain_text"; text: string };
export type HeaderBlock = { type: "header"; text: { type: "plain_text"; text: string } };
export type SectionBlock = { type: "section"; text?: TextObject; fields?: TextObject[] };
export type ContextBlock = { type: "context"; elements: TextObject[] };
export type DividerBlock = { type: "divider" };
export type Block = HeaderBlock | SectionBlock | ContextBlock | DividerBlock;

/** Payload for a Slack incoming webhook. `text` is the notification fallback. */
export interface SlackMessage {
  text: string;
  blocks?: Block[];
}

export const mrkdwn = (text: string): TextObject => ({ type: "mrkdwn", text });
export const header = (text: string): HeaderBlock => ({ type: "header", text: { type: "plain_text", text } });
export const section = (text: string, fields?: string[]): SectionBlock =>
  fields ? { type: "section", text: mrkdwn(text), fields: fields.map(mrkdwn) } : { type: "section", text: mrkdwn(text) };
export const context = (...lines: string[]): ContextBlock => ({ type: "context", elements: lines.map(mrkdwn) });
export const divider: DividerBlock = { type: "divider" };
