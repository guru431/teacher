const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const source = readFileSync(join(__dirname, "../app/web/static/app.js"), "utf8");

function element() {
  return {
    children: [],
    events: {},
    appendChild(child) { this.children.push(child); },
    addEventListener(type, callback) { this.events[type] = callback; },
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
  };
}

function setup(files, brokenTransfer = false) {
  const input = { ...element(), files };
  Object.defineProperty(input, "value", {
    set(value) { if (value === "") this.files = []; },
  });
  const otherInput = { ...element(), files: [] };
  const list = element();
  const status = element();
  const fields = { "[data-attachments]": list, "[data-record-status]": status };
  const form = {
    querySelector: (selector) => fields[selector] || null,
    querySelectorAll: () => [input, otherInput],
    getAttribute: () => null,
  };
  class DataTransfer {
    constructor() {
      if (brokenTransfer) throw new Error("unsupported");
      this.files = [];
      this.items = { add: (file) => this.files.push(file) };
    }
  }
  runInNewContext(source, {
    document: {
      querySelector: (selector) => selector === "[data-recorder]" ? form : null,
      querySelectorAll: () => [],
      createElement: element,
    },
    navigator: {}, window: {}, DataTransfer,
  });
  return { input, otherInput, list, status };
}

const first = { name: "first.jpg", size: 100, lastModified: 1 };
const second = { name: "second.jpg", size: 200, lastModified: 2 };

test("a stale button removes its file after the selection changes", { timeout: 1000 }, () => {
  const { input, list } = setup([first, second]);
  const dropSecond = list.children[1].children[0].events.click;
  // FileList can return fresh wrappers for the same files.
  input.files = [{ ...second }, { ...first }];
  dropSecond();
  assert.deepEqual(input.files.map((file) => file.name), ["first.jpg"]);
});

test("removing a file leaves the other input intact", { timeout: 1000 }, () => {
  const { input, otherInput, list } = setup([first, second]);
  otherInput.files = [{ name: "voice.mp3", size: 10, lastModified: 3 }];
  otherInput.events.change();
  list.children[1].children[0].events.click();
  assert.deepEqual(input.files.map((file) => file.name), ["first.jpg"]);
  assert.equal(otherInput.files[0].name, "voice.mp3");
});

test("an old browser preserves unselected files and explains the limitation", { timeout: 1000 }, () => {
  const { input, list, status } = setup([first, second], true);
  list.children[0].children[0].events.click();
  assert.deepEqual(input.files, [first, second]);
  assert.match(status.textContent, /Выберите нужные файлы заново/);
});

test("an old browser can clear a single selected file", { timeout: 1000 }, () => {
  const { input, list } = setup([first], true);
  list.children[0].children[0].events.click();
  assert.equal(input.files.length, 0);
});
