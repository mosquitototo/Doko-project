import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

let server, View;

before(async () => {
  server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom", optimizeDeps: { noDiscovery: true, include: [] } });
  View = (await server.ssrLoadModule("/src/components/ui/MarkdownRenderedContent.tsx")).default;
});

after(async () => { await server.close(); });

function render(markdown, linksAsText = false) {
  return renderToStaticMarkup(React.createElement(View, { markdown, linksAsText, requireLinkModifier: !linksAsText })).replace(/<style>[^]*?<\/style>/g, "");
}

test("shared Markdown preserves headings, lists, combined formats and literal evidence", () => {
  const markdown = [
    "----------", "", "# Heading", "## Subheading", "", "- List", "", "1. Item", "",
    "***`mixed`*** ~~removed~~", "next line", "",
    "<script>raw</script>", "", "![image](https://example.org/i.png)",
    '<a href="https://example.org/hidden">text</a>', "",
    "[unsafe](javascript:bad) [safe](https://example.org) www.example.org [www.test](http://www.test.org)", "",
    "| first | second |", "| --- | --- |", "| **bold** | *italic* |",
  ].join("\n");
  const html = render(markdown);
  assert.match(html, /<hr\s*\/>/);
  assert.match(html, /<h1>Heading<\/h1>/);
  assert.match(html, /<h2>Subheading<\/h2>/);
  assert.match(html, /<ul>\s*<li>List<\/li>/);
  assert.match(html, /<ol>\s*<li>Item<\/li>/);
  assert.match(html, /<em><strong><code>mixed<\/code><\/strong><\/em>/);
  assert.match(html, /<del>removed<\/del>/);
  assert.match(html, /&lt;script&gt;raw&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script|<img|href="javascript:/i);
  assert.match(html, /href="https:\/\/example.org"/);
  assert.match(html, /href="https:\/\/www.example.org"/);
  assert.match(html, /href="http:\/\/www.test.org"/);
  assert.equal(html.match(/<a /g)?.length, 4);
  assert.match(html, /<td[^>]*><strong>bold<\/strong>/);
  assert.match(html, /<td[^>]*><em>italic<\/em>/);
});

test("Markdown checklists preserve completed and pending states without enabling HTML inputs", () => {
  const html = render("- [x] done\n- [ ] pending\n\n<input type=\"text\">");
  assert.match(html, /<input[^>]*disabled[^>]*checked[^>]*\/> done/);
  assert.match(html, /<input[^>]*disabled[^>]*\/> pending/);
  assert.match(html, /&lt;input/);
});

test("Catbot link labels are ordinary text and retain their Markdown formatting", () => {
  const html = render("[**Example label**](https://example.com)", true);
  assert.match(html, /<strong>Example label<\/strong>/);
  assert.doesNotMatch(html, /<a |https:/);
});

test("Catbot bare URLs and angle-bracket links have no link node", () => {
  for (const markdown of ["https://example.com", "<https://example.com>"]) {
    const html = render(markdown, true);
    assert.match(html, /https:\/\/example\.com/);
    assert.doesNotMatch(html, /<a /);
  }
});

test("Catbot URL rendering does not rewrite inline code", () => {
  const html = render("`[literal](https://example.com)`", true);
  assert.match(html, /<code>\[literal\]\(https:\/\/example\.com\)<\/code>/);
});

test("malformed Markdown remains readable and deeply nested markup stays literal", () => {
  assert.match(render("**unfinished\n[broken](foo"), /\*\*unfinished\n\[broken\]\(foo/);
  const html = render("> ".repeat(512) + "<script>raw</script>");
  assert.match(html, /&lt;script&gt;raw&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script|<blockquote/);
});
