/**
 * Headless harness for dashboard auto-refresh behavior.
 * Loads dashboard/static/app.js against a tiny fake DOM (no extra packages).
 */
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const INDEX_HTML = fs.readFileSync(path.join(ROOT, "dashboard", "static", "index.html"), "utf8");
const APP_JS = fs.readFileSync(path.join(ROOT, "dashboard", "static", "app.js"), "utf8");

class ClassList {
  constructor(el) {
    this.el = el;
    this.set = new Set();
  }
  add(...names) {
    names.forEach((n) => n && this.set.add(n));
    this.sync();
  }
  remove(...names) {
    names.forEach((n) => this.set.delete(n));
    this.sync();
  }
  toggle(name, force) {
    if (force === true) this.set.add(name);
    else if (force === false) this.set.delete(name);
    else if (this.set.has(name)) this.set.delete(name);
    else this.set.add(name);
    this.sync();
    return this.set.has(name);
  }
  contains(name) {
    return this.set.has(name);
  }
  sync() {
    this.el._className = [...this.set].join(" ");
  }
  replaceFrom(className) {
    this.set = new Set(String(className || "").split(/\s+/).filter(Boolean));
    this.el._className = [...this.set].join(" ");
  }
}

class FakeElement {
  constructor(id = "", tag = "div") {
    this.id = id;
    this.tagName = String(tag).toUpperCase();
    this._className = "";
    this.classList = new ClassList(this);
    this._innerHTML = "";
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.checked = false;
    this.scrollTop = 0;
    this.attrs = {};
    this.listeners = {};
    this.children = [];
    this.parent = null;
    this.style = {};
    const icon = tag === "button" ? new FakeElement("", "svg") : null;
    if (icon) {
      icon.classList.add("icon");
      icon.parent = this;
      this.children.push(icon);
    }
  }
  get className() {
    return this._className;
  }
  set className(value) {
    this.classList.replaceFrom(value);
  }
  get innerHTML() {
    return this._innerHTML;
  }
  set innerHTML(value) {
    this._innerHTML = String(value ?? "");
  }
  get src() {
    return this.attrs.src || "";
  }
  set src(value) {
    this.attrs.src = value;
  }
  get href() {
    return this.attrs.href || "";
  }
  set href(value) {
    this.attrs.href = value;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, event = {}) {
    for (const fn of this.listeners[type] || []) fn({ target: this, ...event });
  }
  querySelector(sel) {
    if (sel === ".icon") return this.children.find((c) => c.classList.contains("icon")) || this.children[0] || new FakeElement("", "svg");
    return this.children[0] || null;
  }
  querySelectorAll(sel) {
    if (sel === ".seg-btn") return [];
    return [];
  }
  closest() {
    return null;
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some((c) => c.contains(node));
  }
}

function parseIds(html) {
  return [...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
}

function sampleState(overrides = {}) {
  const base = {
    runner: { status: "idle", last_poll_at: "2026-12-30T23:41:06Z", commit: "abc" },
    antigravity_gui: { running: false, process_count: 0 },
    active_agy_account: "controlman756@gmail.com",
    config: {
      watched_repos: [],
      max_slots: 3,
      mode: "persistent",
      maker: "claude",
      checker: "grok",
      agent_pool: ["claude", "grok"],
    },
    valid_agents: ["claude", "grok"],
    accounts: {
      claude: { label: "Claude", provider: "claude", clock_note: "", severity: "info" },
      grok: { label: "Grok Build", provider: "grok", clock_note: "", severity: "info" },
    },
    queue: [],
    parked: {},
    slots: {},
    ci_pending: {},
    quotas: {},
    quota_status: {},
    quota_urgency: {},
    urgency_order: ["claude", "grok"],
    use_next: "claude",
    quota_refresh: {},
    asset_version: "aaa111",
    asset_versions: { "app.js": "aaa111", "style.css": "ccc111" },
    log_tail: [],
    next_assignment: { maker: "claude", checker: "grok" },
    last_assigned: null,
  };
  return { ...base, ...overrides, config: { ...base.config, ...(overrides.config || {}) } };
}

function jsonResponse(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    type: "basic",
    headers: { get: (name) => (String(name).toLowerCase() === "content-type" ? "application/json" : "") },
    json: async () => data,
  };
}

export async function bootDashboard(options = {}) {
  const loadedApp = options.loadedAppVersion || "aaa111";
  const loadedCss = options.loadedCssVersion || "ccc111";
  const elements = new Map();
  for (const id of parseIds(INDEX_HTML)) {
    const tag = INDEX_HTML.includes(`<select id="${id}"`) || INDEX_HTML.includes(`id="${id}"`) && INDEX_HTML.match(new RegExp(`<select[^>]*id="${id}"`))
      ? "select"
      : INDEX_HTML.match(new RegExp(`<button[^>]*id="${id}"`))
      ? "button"
      : INDEX_HTML.match(new RegExp(`<input[^>]*id="${id}"`))
      ? "input"
      : "div";
    const el = new FakeElement(id, tag);
    const classMatch = INDEX_HTML.match(new RegExp(`id="${id}"[^>]*class="([^"]*)"`)) || INDEX_HTML.match(new RegExp(`class="([^"]*)"[^>]*id="${id}"`));
    if (classMatch) el.className = classMatch[1];
    elements.set(id, el);
  }

  const scriptEl = new FakeElement("", "script");
  scriptEl.setAttribute("src", `/static/app.js?v=${loadedApp}`);
  const styleEl = new FakeElement("", "link");
  styleEl.setAttribute("href", `/static/style.css?v=${loadedCss}`);
  styleEl.setAttribute("rel", "stylesheet");

  const docListeners = {};
  const winListeners = {};
  const intervals = [];
  const timeouts = [];
  const fetchCalls = [];
  let reloadCount = 0;
  let hidden = false;
  let stateImpl = options.stateImpl || (async () => sampleState());
  let failState = Boolean(options.failState);
  const store = new Map();

  const document = {
    body: new FakeElement("body", "body"),
    activeElement: null,
    get hidden() {
      return hidden;
    },
    set hidden(value) {
      hidden = Boolean(value);
    },
    getElementById(id) {
      return elements.get(id) || null;
    },
    querySelector(sel) {
      if (String(sel).includes("/static/app.js")) return scriptEl;
      if (String(sel).includes("/static/style.css")) return styleEl;
      return null;
    },
    addEventListener(type, fn) {
      (docListeners[type] ||= []).push(fn);
    },
    dispatch(type) {
      for (const fn of docListeners[type] || []) fn({ type });
    },
  };
  document.activeElement = document.body;

  const sessionStorage = {
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      store.set(key, String(value));
    },
    removeItem(key) {
      store.delete(key);
    },
  };

  const windowObj = {
    location: {
      href: "http://127.0.0.1:8895/",
      reload() {
        reloadCount += 1;
      },
    },
    scrollX: 0,
    scrollY: options.scrollY ?? 240,
    scrollTo(x, y) {
      this.scrollX = x;
      this.scrollY = y;
    },
    addEventListener(type, fn) {
      (winListeners[type] ||= []).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of winListeners[type] || []) fn({ type, ...event });
    },
    sessionStorage,
  };

  let nowMs = options.nowMs ?? Date.parse("2026-12-30T23:41:03.000Z");
  class FakeDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(nowMs);
      else super(...args);
    }
    static now() {
      return nowMs;
    }
  }

  async function fetchImpl(url, init = {}) {
    const href = String(url);
    fetchCalls.push({ url: href, method: (init.method || "GET").toUpperCase() });
    if (href.startsWith("/api/state")) {
      if (failState) throw new Error("network down");
      return jsonResponse(await stateImpl());
    }
    if (href.startsWith("/api/repos")) {
      return jsonResponse({ repos: [] });
    }
    if (href.startsWith("/api/config")) {
      return jsonResponse(sampleState());
    }
    throw new Error(`unexpected fetch ${href}`);
  }

  const sandbox = {
    window: windowObj,
    document,
    fetch: fetchImpl,
    sessionStorage,
    setInterval(fn, ms) {
      const id = intervals.length + 1;
      intervals.push({ id, fn, ms });
      return id;
    },
    setTimeout(fn, ms) {
      const id = timeouts.length + 1;
      timeouts.push({ id, fn, ms });
      return id;
    },
    clearTimeout() {},
    Date: FakeDate,
    Intl,
    URL,
    console,
    Promise,
    decodeURIComponent,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(APP_JS, sandbox, { filename: "dashboard/static/app.js" });

  async function flush() {
    for (let i = 0; i < 12; i += 1) {
      await Promise.resolve();
    }
    await new Promise((resolve) => setImmediate(resolve));
    for (let i = 0; i < 12; i += 1) {
      await Promise.resolve();
    }
  }

  await flush();

  return {
    elements,
    document,
    window: windowObj,
    intervals,
    fetchCalls,
    get reloadCount() {
      return reloadCount;
    },
    setHidden(value) {
      document.hidden = value;
    },
    setFailState(value) {
      failState = Boolean(value);
    },
    setStateImpl(fn) {
      stateImpl = fn;
    },
    advanceMs(ms) {
      nowMs += ms;
    },
    flush,
    stateFetches() {
      return fetchCalls.filter((c) => c.url.startsWith("/api/state"));
    },
    quotaFetches() {
      return fetchCalls.filter((c) => c.url.includes("/api/quotas"));
    },
    updatedText() {
      return elements.get("updatedAt")?.textContent || "";
    },
    staleHidden() {
      return elements.get("staleBanner")?.classList.contains("hidden");
    },
    staleText() {
      return elements.get("staleBannerText")?.textContent || "";
    },
    makerValue() {
      return elements.get("makerSelect")?.value || "";
    },
    setMaker(value) {
      const el = elements.get("makerSelect");
      el.value = value;
      el.dispatch("change");
    },
    async tickPoll() {
      const poll = intervals.find((item) => item.ms === 15000);
      if (!poll) throw new Error("15s poll interval was not registered");
      poll.fn();
      await flush();
    },
    async becomeVisible() {
      document.hidden = false;
      document.dispatch("visibilitychange");
      await flush();
    },
    async focusWindow() {
      windowObj.dispatch("focus");
      await flush();
    },
  };
}
