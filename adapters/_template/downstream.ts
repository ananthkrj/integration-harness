import type { Handoff } from "./types.ts"; // generated on first run
import { section, type SlackMessage } from "../../core/ts/slack.ts";
import type { DownstreamModule } from "../../core/ts/types.ts";

const mod: DownstreamModule<Handoff, SlackMessage> = {
  render: (h) =>
    h.items.map((item) => ({
      id: item.id,
      label: `${item.record_id} → ${h.channel}`,
      payload: { text: item.record_id, blocks: [section(`*${item.record_id}*: ${item.flags.map((f) => f.code).join(", ")}`)] },
      preview: `${item.record_id}: ${item.flags.map((f) => f.message).join("; ")}`,
    })),
};
export const render = mod.render;
