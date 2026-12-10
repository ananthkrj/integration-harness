/** Contract every adapters/<name>/downstream.ts module implements. */
export interface OutboundMessage<P = unknown> {
  /** Stable id used by the delivery ledger: same id => never delivered twice. */
  id: string;
  /** Short human label for logs. */
  label: string;
  payload: P;
  /** Optional plain-text rendering shown as a preview in the terminal. */
  preview?: string;
}

export interface DownstreamModule<H, P = unknown> {
  render(handoff: H): OutboundMessage<P>[];
}

export type HarnessEvent =
  | { event: "post"; label: string; status: number; attempt: number }
  | { event: "retry"; label: string; reason: string; delay: number }
  | { event: "skip"; count: number }
  | { event: "preview"; title: string; text: string }
  | { event: "info" | "error"; message: string };

export const emit = (e: HarnessEvent): void => {
  process.stdout.write(JSON.stringify(e) + "\n");
};
