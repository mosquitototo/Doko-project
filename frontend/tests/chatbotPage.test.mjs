import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("dedicated Catbot has conversation navigation and a compact composer without redundant labels", async () => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom", optimizeDeps: { noDiscovery: true, include: [] } });
  const previousWindow = globalThis.window;
  const previousStorage = globalThis.sessionStorage;
  try {
    globalThis.sessionStorage = { getItem: () => "test-tab", setItem: () => {} };
    const { default: Page } = await server.ssrLoadModule("/src/pages/Chatbot.tsx");
    const { MeContext } = await server.ssrLoadModule("/src/contexts/MeContext.tsx");
    const { ToastProvider } = await server.ssrLoadModule("/src/components/ui/toast.tsx");
    const markup = renderToStaticMarkup(React.createElement(MeContext.Provider, { value: { me: { id: 1, is_admin: true }, reloadMe: async () => {} } }, React.createElement(ToastProvider, null, React.createElement(Page))));
    assert.match(markup, /New conversation/);
    assert.match(markup, /rows="2"/);
    assert.doesNotMatch(markup, />Prompt</);
    assert.doesNotMatch(markup, />Conversation</);
    assert.doesNotMatch(markup, /min-h-\[600px\]/);
    assert.match(markup, /aria-label="Message"/);
  } finally {
    if (previousWindow === undefined) delete globalThis.window; else globalThis.window = previousWindow;
    if (previousStorage === undefined) delete globalThis.sessionStorage; else globalThis.sessionStorage = previousStorage;
    await server.close();
  }
});

test("Catbot keeps a completed response exactly once even when cancellation is pending", async () => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom", optimizeDeps: { noDiscovery: true, include: [] } });
  try {
    const { withChatResponse, orderChatMessages } = await server.ssrLoadModule("/src/api/chat.ts");
    const messages = [
      { id: "prompt", role: "user", metadata: { request_id: "r1" } },
      { id: "notice", role: "assistant", metadata: { run_id: "1", message_kind: "cancel_progress" } },
    ];
    const run = { id: "1", status: "completed", request_id: "r1", response_text: "Result" };
    const completed = withChatResponse(messages, run);
    assert.deepEqual(orderChatMessages(completed).map(m => m.id), ["prompt", "run-1", "notice"]);
    assert.equal(completed.at(-1).content, "Result");
    assert.equal(withChatResponse(completed, run), completed);
    assert.equal(withChatResponse(messages, { ...run, status: "cancelled" }), messages);
  } finally {
    await server.close();
  }
});

test("Catbot keeps wide tables separate from prose and code blocks copyable without active links", async () => {
  const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom", optimizeDeps: { noDiscovery: true, include: [] } });
  try {
    const { default: Message } = await server.ssrLoadModule("/src/components/chat/ChatMessageContent.tsx");
    const { ToastProvider } = await server.ssrLoadModule("/src/components/ui/toast.tsx");
    const html = [
      "| Host | Verdict |", "| --- | --- |", "| **host** | *ok* |", "", "After table",
      "", "~~~powershell", "Get-Item 'test'", "~~~", "", "~~~unknown", "<script>raw</script>", "~~~",
      "", "[Link](https://example.org) ***`inline`***",
    ].join("\n");
    const output = renderToStaticMarkup(React.createElement(ToastProvider, null, React.createElement(Message, { html })));
    assert.match(output, /<table[^>]*>[^]*?<strong>host<\/strong>[^]*?<em>ok<\/em>[^]*?<\/table><\/div>\s*<p>After table<\/p>/);
    assert.equal(output.match(/title="Copy code"/g)?.length, 2);
    assert.match(output, /powershell/i);
    assert.match(output, /hljs-/);
    assert.match(output, /&lt;script&gt;raw&lt;\/script&gt;/);
    assert.match(output, /<em><strong><code>inline<\/code><\/strong><\/em>/);
    assert.doesNotMatch(output, /<a |<script|<style|contenteditable="true"/i);
  } finally {
    await server.close();
  }
});
