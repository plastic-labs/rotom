import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const DIR =
  process.env.ROTOM_OPENCLAW_CAPTURE ||
  path.join(os.homedir(), ".openclaw", "rotom-capture");

function append(sessionId, rec) {
  if (!sessionId) return;
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  const file = path.join(DIR, `${sessionId}.jsonl`);
  fs.appendFileSync(file, `${JSON.stringify(rec)}\n`, { mode: 0o600 });
}

function safe(fn) {
  try {
    fn();
  } catch {
    // Capture must never break the model call.
  }
}

export default definePluginEntry({
  id: "rotom-capture",
  name: "Rotom Capture",
  register(api) {
    api.on(
      "llm_input",
      (event, ctx) => {
        safe(() =>
          append(event.sessionId, {
            v: 1,
            type: "llm_input",
            ts: new Date().toISOString(),
            runId: event.runId,
            sessionId: event.sessionId,
            sessionKey: ctx?.sessionKey,
            provider: event.provider,
            model: event.model,
            systemPrompt: event.systemPrompt || "",
            prompt: event.prompt,
            historyMessages: event.historyMessages || [],
            tools: event.tools || [],
            imagesCount: event.imagesCount || 0,
          }),
        );
      },
      { priority: 0 },
    );
    api.on(
      "llm_output",
      (event, ctx) => {
        safe(() =>
          append(event.sessionId, {
            v: 1,
            type: "llm_output",
            ts: new Date().toISOString(),
            runId: event.runId,
            sessionId: event.sessionId,
            sessionKey: ctx?.sessionKey,
            provider: event.provider,
            model: event.model,
            usage: event.usage || {},
            assistantTexts: event.assistantTexts || [],
          }),
        );
      },
      { priority: 0 },
    );
  },
});
