/**
 * `leo --tui` entry point for the Node/Ink frontend.
 *
 * The Python launcher forwards only launch facts (API URL, protocol version,
 * model, provider, resume id, cwd). Everything else is negotiated here over
 * the gateway protocol, so the screen never imports LEO.
 */

import React from "react";
import { render } from "ink";

import { App } from "./app";
import { TuiClient } from "./client";
import type { Bootstrap, ConversationFeed } from "./protocol";

async function main(): Promise<void> {
  const baseUrl = process.env.LEO_TUI_API_URL || "http://127.0.0.1:8765";
  const client = new TuiClient(baseUrl);

  let bootstrap: Bootstrap;
  try {
    bootstrap = await client.connect();
  } catch (error) {
    console.error(`LEO TUI: ${String(error)}`);
    console.error(`Is \`leo serve\` running at ${baseUrl}?`);
    process.exitCode = 1;
    return;
  }

  const resumeId = process.env.LEO_TUI_CONVERSATION;
  let initialFeed: ConversationFeed | null = null;
  if (resumeId) {
    try {
      const resumed = await client.rpc<{
        conversation: { id: string };
        feed: ConversationFeed | null;
      }>("session.resume", { conversation_id: resumeId });
      bootstrap.conversation_id = resumed.conversation.id;
      initialFeed = resumed.feed;
    } catch (error) {
      console.error(`LEO TUI: could not resume ${resumeId}: ${String(error)}`);
    }
  }

  const instance = render(
    <App client={client} bootstrap={bootstrap} initialFeed={initialFeed} />,
    { exitOnCtrlC: false },
  );
  await instance.waitUntilExit();
}

void main();
