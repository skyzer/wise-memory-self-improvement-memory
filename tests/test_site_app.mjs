import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const SITE_DIR = path.resolve(import.meta.dirname, "..", "site");
const APP_JS = fs.readFileSync(path.join(SITE_DIR, "app.js"), "utf8");

class FakeElement {
  constructor(tag, { id = "", value = "", attrs = {} } = {}) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.value = value;
    this.className = "";
    this.attrs = { ...attrs };
    this.dataset = {};
    this.children = [];
    this.listeners = new Map();
    this._text = "";
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  addEventListener(ev, fn) {
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }
  dispatch(ev, payload = {}) {
    for (const fn of this.listeners.get(ev) || []) {
      fn({ preventDefault() {}, ...payload });
    }
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      if (node instanceof FakeElement) {
        if (sel === "[data-copy]" && node.getAttribute("data-copy") !== null) out.push(node);
        for (const c of node.children) walk(c);
      }
    };
    walk(this);
    return out;
  }
  findAll(pred) {
    const out = [];
    const walk = (node) => {
      if (node instanceof FakeElement) {
        if (pred(node)) out.push(node);
        for (const c of node.children) walk(c);
      }
    };
    walk(this);
    return out;
  }
}

class FakeTextNode {
  constructor(text) {
    this.textContent = String(text);
  }
}

function mountApp({ apiValue = "https://api.wisemem.ai", fetchImpl }) {
  const form = new FakeElement("form", { id: "grader-form" });
  const repoInput = new FakeElement("input", { id: "grader-repo-input", value: "pydantic/pydantic" });
  const apiInput = new FakeElement("input", { id: "grader-api-input", value: apiValue });
  const output = new FakeElement("div", { id: "grader-output" });
  const meta = new FakeElement("meta", { attrs: { name: "wisemem-api-origins", content: "https://api.wisemem.ai" } });
  const presetPydantic = new FakeElement("button", { attrs: { "data-preset-repo": "pydantic/pydantic" } });
  const presetHttpx = new FakeElement("button", { attrs: { "data-preset-repo": "encode/httpx" } });

  const byId = new Map([
    ["grader-form", form],
    ["grader-repo-input", repoInput],
    ["grader-api-input", apiInput],
    ["grader-output", output],
  ]);

  const docListeners = new Map();
  const document = {
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (text) => new FakeTextNode(text),
    getElementById: (id) => byId.get(id) || null,
    querySelector: (sel) => (sel === 'meta[name="wisemem-api-origins"]' ? meta : null),
    querySelectorAll: (sel) => {
      if (sel === "[data-preset-repo]") return [presetPydantic, presetHttpx];
      return [];
    },
    addEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    },
  };

  const windowObj = {
    location: { protocol: "https:", origin: "https://wisemem.ai" },
    fetch: fetchImpl,
    setTimeout,
  };

  const ctx = vm.createContext({
    window: windowObj,
    document,
    URL,
    AbortController,
    navigator: {},
    console,
  });
  vm.runInContext(APP_JS, ctx);
  for (const fn of docListeners.get("DOMContentLoaded") || []) fn();

  return { form, repoInput, apiInput, output, presetPydantic, presetHttpx };
}

test("startup and preset clicks perform ZERO API requests even when API URL is prefilled", () => {
  let fetchCalls = 0;
  const { output, presetHttpx, repoInput } = mountApp({
    apiValue: "https://api.wisemem.ai",
    fetchImpl: () => {
      fetchCalls += 1;
      throw new Error("should not fetch on startup or preset click");
    },
  });

  assert.equal(fetchCalls, 0);
  assert.match(output.textContent, /pydantic\/pydantic/);
  assert.match(output.textContent, /Verified Benchmark Sample/);

  presetHttpx.dispatch("click");
  assert.equal(fetchCalls, 0);
  assert.equal(repoInput.value, "encode/httpx");
  assert.match(output.textContent, /encode\/httpx/);
  assert.match(output.textContent, /1,488|1488|Verified Benchmark Sample/);
});

test("live submit renders badge preview img, markdown copy button, scope metadata, and warnings", async () => {
  const calls = [];
  const { form, repoInput, output } = mountApp({
    apiValue: "https://api.wisemem.ai",
    fetchImpl: async (url, opts) => {
      calls.push({ url, opts });
      return {
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            schema: "sim.public_grade.v1",
            full_name: "skyzer/wise-memory-self-improvement-memory",
            head_sha: "772eb54979d93a2aa81f05a659928f467d48135a",
            cached: false,
            agent_readiness_grade: "A",
            heuristic_score: 96,
            heuristic_disclaimer: "Heuristic shallow scan.",
            badge_url: "/api/badge/skyzer/wise-memory-self-improvement-memory.svg",
            scan: {
              window: {
                commits_scanned: 42,
                files_inspected_commits: 6,
                scan_mode: "github_api_shallow",
                partial: true,
              },
              warnings: ["Sampled 6 of 14 fix/revert commits."],
              counts: { revert_commits: 0, fix_commits: 6, model_or_prompt_commits: 1 },
              detected_runners: ["pytest", "unittest"],
              hotspots: [{ file: "src/wisemem_agent/autocapture.py" }],
            },
          }),
      };
    },
  });

  repoInput.value = "skyzer/wise-memory-self-improvement-memory";
  form.dispatch("submit");
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "https://api.wisemem.ai/api/scan");
  assert.match(output.textContent, /Heuristic score 96\/100/);
  assert.match(output.textContent, /Shallow API Grade/);
  assert.match(output.textContent, /File-detail commits inspected: 6/);
  assert.match(output.textContent, /Sampled 6 of 14 fix\/revert commits/);

  const imgs = output.findAll((n) => n.tagName === "IMG");
  assert.equal(imgs.length, 1);
  assert.equal(
    imgs[0].getAttribute("src"),
    "https://api.wisemem.ai/api/badge/skyzer/wise-memory-self-improvement-memory.svg?v=772eb54979d9"
  );

  const copyBtns = output.findAll((n) => n.getAttribute("data-copy") !== null);
  assert.ok(
    copyBtns.some((b) =>
      b.getAttribute("data-copy").includes(
        "[![Wise Memory](https://api.wisemem.ai/api/badge/skyzer/wise-memory-self-improvement-memory.svg)](https://wisemem.ai/#grader)"
      )
    )
  );
});

test("stale live response is suppressed when superseded by preset click or newer submit", async () => {
  const pending = [];
  const { form, repoInput, output, presetHttpx } = mountApp({
    apiValue: "https://api.wisemem.ai",
    fetchImpl: (url, opts) =>
      new Promise((resolve, reject) => {
        pending.push({ url, opts, resolve, reject });
      }),
  });

  repoInput.value = "slow/repo";
  form.dispatch("submit");
  assert.equal(pending.length, 1);
  assert.equal(pending[0].opts.signal.aborted, false);

  // User clicks a preset before the slow API returns -> aborts in-flight & renders preset.
  presetHttpx.dispatch("click");
  assert.equal(pending[0].opts.signal.aborted, true);
  assert.match(output.textContent, /encode\/httpx/);

  // Even if the slow promise resolves anyway (non-AbortError), stale sequence is ignored.
  pending[0].resolve({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({ full_name: "slow/repo", agent_readiness_grade: "A", scan: {} }),
  });
  await new Promise((r) => setTimeout(r, 20));
  assert.match(output.textContent, /encode\/httpx/);
  assert.doesNotMatch(output.textContent, /slow\/repo/);
});

test("non-JSON error response shows explicit error and local fallback CLI command", async () => {
  const { form, repoInput, output } = mountApp({
    apiValue: "https://api.wisemem.ai",
    fetchImpl: async () => ({
      ok: false,
      status: 503,
      text: async () => "<html><body>Edge temporarily unavailable</body></html>",
    }),
  });

  repoInput.value = "owner/demo";
  form.dispatch("submit");
  await new Promise((r) => setTimeout(r, 20));

  assert.match(output.textContent, /API error \(503\): Unexpected non-JSON response/);
  assert.match(output.textContent, /uvx wisemem scan/);
});

test("HTTP 200 HTML, HTTP 204 empty, and malformed HTTP 200 JSON render errors instead of fabricated grades", async () => {
  for (const [label, resp] of [
    ["200 HTML", { ok: true, status: 200, text: async () => "<html><body>Login wall</body></html>" }],
    ["204 empty", { ok: true, status: 204, text: async () => "" }],
    ["200 missing scan", { ok: true, status: 200, text: async () => JSON.stringify({ hello: "world" }) }],
    ["200 invalid grade Z", { ok: true, status: 200, text: async () => JSON.stringify({ agent_readiness_grade: "Z", scan: {} }) }],
    ["200 empty scan object", { ok: true, status: 200, text: async () => JSON.stringify({ agent_readiness_grade: "A", scan: {} }) }],
  ]) {
    const { form, repoInput, output } = mountApp({
      apiValue: "https://api.wisemem.ai",
      fetchImpl: async () => resp,
    });
    repoInput.value = "owner/demo";
    form.dispatch("submit");
    await new Promise((r) => setTimeout(r, 20));

    assert.match(output.textContent, /API error/, `expected error for ${label}`);
    assert.doesNotMatch(output.textContent, /Heuristic Cloud Grade|Shallow API Grade/, `fabricated grade for ${label}`);
    assert.match(output.textContent, /uvx wisemem scan/, `missing local fallback for ${label}`);
  }
});
