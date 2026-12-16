/**
 * In-app User Guide (/help): article list, anchors shared with the API knowledge base, safe rendering.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { renderToStaticMarkup } from "react-dom/server";

import { GuideMarkdown } from "@/components/user-guide/GuideMarkdown";
import {
  GUIDE_ARTICLES,
  GUIDE_CATEGORIES,
  guideNeighbours,
  guideSectionAnchor,
  searchGuide,
  stripGuideTitle,
} from "@/lib/user-guide/guide";

const ROOT = path.resolve(__dirname, "..", "..");
const PUBLIC_DIR = path.join(ROOT, "public", "user-guide");
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), "utf8");

test("every guide article has a public markdown file whose title matches", () => {
  const slugs = GUIDE_ARTICLES.map((a) => a.slug);
  assert.equal(new Set(slugs).size, slugs.length, "unique slugs");
  for (const article of GUIDE_ARTICLES) {
    const file = path.join(PUBLIC_DIR, `${article.slug}.md`);
    assert.ok(fs.existsSync(file), `missing ${file}`);
    const firstLine = fs.readFileSync(file, "utf8").split("\n")[0];
    assert.equal(firstLine, `# ${article.title}`, article.slug);
    assert.ok(GUIDE_CATEGORIES.some((c) => c.key === article.category), article.slug);
  }
  const files = fs.readdirSync(PUBLIC_DIR).filter((f) => f.endsWith(".md")).map((f) => f.replace(/\.md$/, ""));
  assert.deepEqual([...files].sort(), [...slugs].sort(), "no orphan markdown files");
});

test("guide links inside articles point at existing guides", () => {
  const known = new Set(GUIDE_ARTICLES.map((a) => a.slug));
  for (const article of GUIDE_ARTICLES) {
    const text = fs.readFileSync(path.join(PUBLIC_DIR, `${article.slug}.md`), "utf8");
    for (const match of text.matchAll(/\]\(\/help\/([a-z0-9-]+)/g)) assert.ok(known.has(match[1]), `${article.slug} -> ${match[1]}`);
  }
});

test("section anchors follow the API knowledge-base slug rule", () => {
  assert.equal(guideSectionAnchor("What this page is for"), "what-this-page-is-for");
  assert.equal(guideSectionAnchor("Costs and the PnL calendar"), "costs-and-the-pnl-calendar");
  assert.equal(guideSectionAnchor("Request a refinement (V2)"), "request-a-refinement-v2");
  assert.equal(guideSectionAnchor("!!!"), "section");
  assert.equal(guideSectionAnchor("x".repeat(80)).length, 60);
});

test("rendered headings carry the anchors the AI Assistant links to", () => {
  const html = renderToStaticMarkup(<GuideMarkdown source={"## Step by step\n1. Click **Preview Data**.\n\n## Related guides\n- [Credits](/help/credits-and-plans)"} />);
  assert.ok(html.includes('id="step-by-step"'));
  assert.ok(html.includes('id="related-guides"'));
  assert.ok(html.includes('href="/help/credits-and-plans"'));
  assert.ok(html.includes("<strong"));
});

test("guide rendering never outputs raw HTML or unsafe links", () => {
  const html = renderToStaticMarkup(<GuideMarkdown source={"## A\n<script>alert(1)</script>\n\n[x](javascript:alert(1)) [y](https://evil.test)"} />);
  assert.ok(!html.includes("<script"));
  assert.ok(!html.includes('href="javascript'));
  assert.ok(!html.includes('href="https://evil.test"'));
});

test("title line is stripped, search and neighbours work", () => {
  assert.equal(stripGuideTitle("# Title\n\nBody"), "\nBody");
  assert.ok(searchGuide("drawdown").some((a) => a.slug === "backtest-report"));
  assert.ok(searchGuide("password").some((a) => a.slug === "account-sign-in"));
  assert.equal(searchGuide("").length, GUIDE_ARTICLES.length);
  assert.equal(guideNeighbours(GUIDE_ARTICLES[0].slug).previous, undefined);
  assert.equal(guideNeighbours(GUIDE_ARTICLES[1].slug).previous?.slug, GUIDE_ARTICLES[0].slug);
});

test("restricted guides carry an access note; /help is protected and in the sidebar", () => {
  for (const slug of ["brokers", "live-trading", "alerts"]) {
    assert.ok(GUIDE_ARTICLES.find((a) => a.slug === slug)?.access, slug);
  }
  assert.ok(read("middleware.ts").includes("'/help'"));
  assert.ok(read("components/layout/Sidebar.tsx").includes('{ icon: BookOpen, label: "User Guide", href: "/help" }'));
});
