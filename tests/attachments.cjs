const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const { File } = require("node:buffer");

const source = readFileSync(join(__dirname, "../app/web/static/app.js"), "utf8");

function element(tag) {
  return {
    tag,
    children: [],
    events: {},
    appendChild(child) { this.children.push(child); },
    addEventListener(type, callback) { this.events[type] = callback; },
    querySelector(selector) { return this.children.find((child) => child.tag === selector); },
    pause() { this.paused = true; },
    remove() { this.removed = true; },
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
  };
}

function setup(files, brokenTransfer = false, microphone = false, recorderFailure = null) {
  const input = { ...element(), files };
  Object.defineProperty(input, "value", {
    set(value) { if (value === "") this.files = []; },
  });
  const otherInput = { ...element(), files: [] };
  const list = element();
  const status = element();
  const fields = { "[data-attachments]": list, "[data-record-status]": status };
  const form = {
    ...element(),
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
  const start = element();
  const stop = element();
  const revoked = [];
  const track = { stop() { this.stopped = true; } };
  const fallback = { querySelector: () => otherInput };
  let activeRecorder;
  class MediaRecorder {
    events = {};
    constructor() {
      if (recorderFailure === "constructor") throw new Error("unsupported");
      activeRecorder = this;
    }
    addEventListener(name, callback) { this.events[name] = callback; }
    start() {
      if (recorderFailure === "start") throw new Error("cannot start");
      this.state = "recording";
    }
    stop() {
      this.state = "inactive";
      this.events.dataavailable({
        data: new Blob(recorderFailure === "empty" ? [] : ["voice"], { type: "audio/mp4" }),
      });
      this.events.stop();
    }
  }
  if (microphone) {
    fields["[data-record-start]"] = start;
    fields["[data-record-stop]"] = stop;
    fields["[data-record-fallback]"] = fallback;
    form.classList = { add() {}, remove() {} };
  }
  const lifecycle = {};
  runInNewContext(source, {
    document: {
      querySelector: (selector) => selector === "[data-recorder]" ? form : null,
      querySelectorAll: () => [],
      createElement: element,
    },
    navigator: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [track] }) } },
    window: { addEventListener: (name, handler) => { lifecycle[name] = handler; },
              MediaRecorder: microphone ? MediaRecorder : null, DataTransfer },
    MediaRecorder, DataTransfer, Blob, File,
    URL: { createObjectURL: () => "blob:voice", revokeObjectURL: (url) => revoked.push(url) },
    setInterval: () => 1,
    clearInterval: () => {},
  });
  return { input, otherInput, list, status, form, start, stop, revoked, track, fallback, lifecycle,
           recorder: () => activeRecorder };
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

test("successive picks keep separate files even when their names match", { timeout: 1000 }, () => {
  const { input, list } = setup([first]);
  const next = { ...second, name: first.name };
  input.files = [next];
  input.events.change();
  assert.deepEqual(input.files, [first, next]);
  input.files = [];
  input.events.change();
  assert.deepEqual(input.files, [first, next]);
  assert.equal(list.children.length, 2);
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

test("removing the recording stops and revokes its preview", { timeout: 1000 }, async () => {
  const { otherInput, list, form, start, stop, revoked } = setup([first], false, true);
  const manual = { name: "voice.mp3", size: 10, lastModified: 3 };
  otherInput.files = [manual];
  start.events.click();
  await Promise.resolve();
  stop.events.click();

  assert.equal(otherInput.files[1].name, "zapis.mp4");
  assert.equal(otherInput.files[1].type, "audio/mp4");
  const preview = form.children[0];
  const audio = preview.querySelector("audio");
  assert.equal(audio.src, "blob:voice");
  list.children[2].children[0].events.click();

  assert.equal(audio.paused, true);
  assert.equal(preview.removed, true);
  assert.deepEqual(revoked, ["blob:voice"]);
  assert.deepEqual(otherInput.files, [manual]);
});

test("empty, failed and abandoned recordings release the mic without an attachment", { timeout: 1000 }, async () => {
  for (const kind of ["empty", "error", "pagehide"]) {
    const run = setup([], false, true, kind);
    run.start.events.click();
    await Promise.resolve();
    if (kind === "empty") run.stop.events.click();
    if (kind === "error") run.recorder().events.error();
    if (kind === "pagehide") run.lifecycle.pagehide();
    assert.equal(run.otherInput.files.length, 0);
    assert.equal(run.track.stopped, true);
    assert.equal(run.start.hidden, false);
  }
});

test("a recorder startup failure releases the microphone", { timeout: 1000 }, async () => {
  for (const failure of ["constructor", "start"]) {
    const { start, track, fallback } = setup([], false, true, failure);
    start.events.click();
    await new Promise(setImmediate);
    assert.equal(track.stopped, true);
    assert.equal(fallback.hidden, false);
  }
});

test("a study form shows progress with or without a recovery link", { timeout: 1000 }, () => {
  for (const recover of [element(), null]) {
    const status = { ...element(), hidden: true };
    const form = { ...element(), getAttribute: () => "Готовлю подсказку…" };
    const fields = {
      ".study-controls": element(),
      "[data-study-toggle]": { ...element(), setAttribute() {} },
      "[data-study-status]": status,
      "[data-study-recover]": recover,
    };
    const study = {
      getAttribute: () => "123",
      classList: { toggle() {} },
      querySelector: (selector) => fields[selector] ?? null,
      querySelectorAll: () => [form],
    };
    runInNewContext(source, {
      document: {
        querySelector: (selector) => selector === "[data-study-session]" ? study : null,
        querySelectorAll: () => [],
      },
      window: { setTimeout(callback) { callback(); }, addEventListener() {} },
    });
    form.events.submit({ defaultPrevented: false });
    assert.equal(status.hidden, false);
    assert.equal(status.textContent.includes("сохранённый разбор"), recover !== null);
    if (recover) assert.equal(recover.hidden, false);
  }
});

test("waiting locks every submit button and restores it on back navigation", { timeout: 1000 }, () => {
  const submitter = { type: "submit", textContent: "Рассказать" };
  const external = { type: "submit", textContent: "Объясни иначе" };
  const disabled = { type: "submit", disabled: true };
  const form = { ...element(), elements: [submitter, external, disabled],
                 getAttribute: () => "Готовлю подсказку…" };
  const events = {};
  runInNewContext(source, {
    document: {
      querySelector: () => null,
      querySelectorAll: (selector) => selector === "form[data-busy]" ? [form] : [],
    },
    window: {
      setTimeout: (callback) => callback(),
      addEventListener: (name, callback) => { events[name] = callback; },
    },
  });
  form.events.submit({ defaultPrevented: false, submitter });
  assert.equal(submitter.textContent, "Готовлю подсказку…");
  assert.equal(external.disabled, true);
  events.pageshow({ persisted: true });
  assert.equal(submitter.textContent, "Рассказать");
  assert.equal(submitter.disabled, false);
  assert.equal(external.disabled, false);
  assert.equal(disabled.disabled, true);
});
