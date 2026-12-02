"use strict";

// The smallest browser app.js needs: a DOM built from index.html, and a fetch
// whose replies the test releases one at a time (tests/test_page.py).

class FakeElement {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.dataset = {};
    this.style = {};
    this.textContent = "";
    this.className = attrs.class || "";
    if ("id" in attrs) this.id = attrs.id;
    if ("disabled" in attrs) this.disabled = true;
    if ("checked" in attrs) this.checked = true;
    for (const name of ["type", "name", "value"]) if (name in attrs) this[name] = attrs[name];
  }

  get classList() {
    const names = () => this.className.split(/\s+/).filter(Boolean);
    const write = (list) => (this.className = list.join(" "));
    return {
      contains: (name) => names().includes(name),
      add: (name) => write([...new Set([...names(), name])]),
      remove: (name) => write(names().filter((n) => n !== name)),
      toggle: (name, force) => {
        const on = force === undefined ? !names().includes(name) : Boolean(force);
        write(on ? [...new Set([...names(), name])] : names().filter((n) => n !== name));
        return on;
      },
    };
  }

  get firstChild() {
    return this.children[0] || null;
  }

  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }

  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }

  removeAttribute(name) {
    delete this.attrs[name];
    delete this[name];
  }

  append(...nodes) {
    for (const node of nodes) {
      node.remove();
      node.parent = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of [...this.children]) child.remove();
    this.append(...nodes);
  }

  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((child) => child !== this);
    this.parent = null;
  }

  *descendants() {
    for (const child of this.children) {
      yield child;
      yield* child.descendants();
    }
  }

  // Supports the selectors app.js uses: tag, .class and tag[attr=value].
  querySelectorAll(selector) {
    const match = /^([a-z]*)(?:\.([\w-]+))?(?:\[(\w+)=(\w+)\])?$/.exec(selector);
    if (!match) throw new Error(`fake DOM: unsupported selector ${selector}`);
    const [, tag, cls, attr, value] = match;
    return [...this.descendants()].filter(
      (el) =>
        (!tag || el.tagName === tag.toUpperCase()) &&
        (!cls || el.classList.contains(cls)) &&
        (!attr || String(el[attr] ?? el.getAttribute(attr)) === value),
    );
  }

  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }

  dispatch(type, extra = {}) {
    const event = { type, target: this, preventDefault() {}, ...extra };
    for (const listener of this.listeners[type] || []) listener(event);
  }

  // A disabled button ignores clicks; a link with `download` saves its target.
  click() {
    if (this.disabled) return;
    if (this.tagName === "A" && this.download !== undefined) {
      __browser.downloads.push({ name: this.download, href: this.href });
      return;
    }
    this.dispatch("click");
    if (this.tagName === "BUTTON" && this.type === "submit") {
      let form = this.parent;
      while (form && form.tagName !== "FORM") form = form.parent;
      if (form) form.dispatch("submit");
    }
  }
}

function __build(node) {
  const el = new FakeElement(node.tag, node.attrs);
  el.textContent = node.text;
  for (const child of node.children) el.append(__build(child));
  return el;
}

const __browser = {
  requests: [],
  downloads: [],
  root: null,
};

function __load(tree) {
  __browser.root = __build(tree);
  globalThis.document = {
    body: __browser.root.querySelectorAll("body")[0],
    getElementById: (id) => [...__browser.root.descendants()].find((el) => el.id === id) || null,
    querySelectorAll: (selector) => __browser.root.querySelectorAll(selector),
    createElement: (tag) => new FakeElement(tag),
  };
}

class FormData {
  constructor() {
    this.entries = [];
  }
  // Like the real one, keeps files and turns every other value into a string.
  append(name, value) {
    this.entries.push([name, typeof value === "object" ? value : String(value)]);
  }
  set(name, value) {
    this.entries = this.entries.filter(([n]) => n !== name);
    this.append(name, value);
  }
}

// What the test can see of a request: each field, with files shown by name.
function __describeBody(body) {
  if (!body) return null;
  return body.entries.map(([name, value]) => [name, typeof value === "object" ? `file:${value.name}` : value]);
}

function fetch(url, init = {}) {
  return new Promise((resolve, reject) => {
    __browser.requests.push({
      url,
      method: init.method || "GET",
      fields: __describeBody(init.body),
      resolve,
      reject,
      finishBody: null,
    });
  });
}

// Releases request `index`: a network failure, or a reply whose body arrives
// with it or, with holdBody, only when __finishBody(index) is called.
function __reply(index, { status = 200, statusText = "", headers = {}, blob = null, json = null, holdBody = false, networkError = false }) {
  const request = __browser.requests[index];
  if (networkError) return request.reject(new TypeError("NetworkError"));
  let bodyArrived;
  const body = holdBody ? new Promise((resolve) => (bodyArrived = resolve)) : Promise.resolve();
  request.finishBody = () => bodyArrived();
  const lower = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  request.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText,
    headers: { get: (name) => lower[name.toLowerCase()] ?? null },
    blob: () => body.then(() => ({ label: blob })),
    json: () => body.then(() => {
      if (json === null) throw new SyntaxError("not JSON");
      return json;
    }),
  });
}

function __finishBody(index) {
  __browser.requests[index].finishBody();
}

globalThis.window = globalThis;
globalThis.devicePixelRatio = 1;
globalThis.addEventListener = () => {};
globalThis.setTimeout = () => 0;
globalThis.URL = {
  createObjectURL: (blob) => `blob:${blob.label}`,
  revokeObjectURL: () => {},
};
