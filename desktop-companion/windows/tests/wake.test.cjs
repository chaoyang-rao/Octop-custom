"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");
const { PassThrough } = require("node:stream");
const {
  validSession,
  locateVoice,
  missingVoiceMessage,
  mapHelperEvent,
  WakeListener,
} = require("../wake.cjs");

const SESSION = "123e4567-e89b-12d3-a456-426614174000";
const OTHER = "123e4567-e89b-12d3-a456-426614174001";

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dora-wake-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function writeVoiceTree(root) {
  const voice = path.join(root, "voice");
  fs.mkdirSync(path.join(voice, "model"), { recursive: true });
  fs.writeFileSync(path.join(voice, "libvosk.dll"), "vosk");
  fs.writeFileSync(path.join(voice, "libgcc_s_seh-1.dll"), "gcc");
  fs.writeFileSync(path.join(root, "DoraWake.exe"), "helper");
  return voice;
}

function fakeChild() {
  const child = new EventEmitter();
  child.stdin = new PassThrough();
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  child.killed = false;
  child.kill = () => {
    child.killed = true;
    child.emit("exit", 0);
  };
  child.stdin.end = () => {};
  return child;
}

test("wake session ids must be UUID strings", () => {
  assert.equal(validSession(SESSION), true);
  assert.equal(validSession(SESSION.toUpperCase()), true);
  for (const value of [
    "",
    "session",
    "123e4567-e89b-12d3-a456-42661417400",
    "../" + SESSION,
    SESSION + "\n",
    12,
    null,
  ])
    assert.equal(validSession(value), false);
});

test("missing helper, library or model reports a visible offline-voice error", (t) => {
  const root = tempDir(t);
  assert.throws(() => locateVoice(root), { message: missingVoiceMessage() });
  fs.writeFileSync(path.join(root, "DoraWake.exe"), "helper");
  assert.throws(() => locateVoice(root), { message: missingVoiceMessage() });
  const voice = path.join(root, "voice");
  fs.mkdirSync(path.join(voice, "model"), { recursive: true });
  assert.throws(() => locateVoice(root), { message: missingVoiceMessage() });
  fs.writeFileSync(path.join(voice, "libvosk.dll"), "vosk");
  const found = locateVoice(root);
  assert.equal(found.helper, path.join(root, "DoraWake.exe"));
  assert.equal(found.library, path.join(voice, "libvosk.dll"));
  assert.equal(found.model, path.join(voice, "model"));
  assert.equal(found.directory, voice);
});

test("helper recognition lines become wake events keyed by the active session", () => {
  assert.deepEqual(
    mapHelperEvent(
      { type: "wakePartial", session: SESSION, text: "你好" },
      SESSION,
    ),
    { type: "wakePartial", contextKey: SESSION, text: "你好" },
  );
  assert.deepEqual(
    mapHelperEvent(
      { type: "wakeFinal", session: SESSION, text: "打开聊天" },
      SESSION,
    ),
    { type: "wakeFinal", contextKey: SESSION, text: "打开聊天" },
  );
  assert.deepEqual(
    mapHelperEvent(
      { type: "wakeError", session: SESSION, error: "麦克风无法启动。" },
      SESSION,
    ),
    { type: "wakeError", contextKey: SESSION, error: "麦克风无法启动。" },
  );
  assert.equal(
    mapHelperEvent(
      { type: "wakePartial", session: OTHER, text: "忽略" },
      SESSION,
    ),
    null,
  );
  assert.equal(
    mapHelperEvent({ type: "audio", session: SESSION, pcm: "AAAA" }, SESSION),
    null,
  );
});

test("startWake requires login and a UUID, and missing assets stay visible", async (t) => {
  const root = tempDir(t);
  const events = [];
  const listener = new WakeListener({
    resources: root,
    emit: (value) => events.push(value),
    spawn: () => {
      throw new Error("helper should not start");
    },
  });
  await assert.rejects(listener.start(SESSION, { authenticated: false }), {
    message: "请先登录。",
  });
  await assert.rejects(listener.start("not-a-uuid", { authenticated: true }), {
    message: "监听会话无效。",
  });
  await assert.rejects(listener.start(SESSION, { authenticated: true }), {
    message: missingVoiceMessage(),
  });
  assert.deepEqual(events, []);
});

test("stopWake only stops the matching session and logout stops listening", async (t) => {
  const root = tempDir(t);
  writeVoiceTree(root);
  const events = [];
  const children = [];
  const commands = [];
  const listener = new WakeListener({
    resources: root,
    emit: (value) => events.push(value),
    spawn: () => {
      const child = fakeChild();
      children.push(child);
      child.stdin.on("data", (chunk) => {
        for (const line of String(chunk).split("\n")) {
          if (!line) continue;
          const value = JSON.parse(line);
          commands.push(value);
          if (value.op === "start")
            child.stdout.write(
              JSON.stringify({ type: "wakeStarted", session: value.session }) +
                "\n",
            );
        }
      });
      return child;
    },
  });
  await listener.start(SESSION, { authenticated: true });
  assert.equal(listener.session, SESSION);
  assert.equal(commands[0].op, "start");
  assert.equal(commands[0].session, SESSION);
  assert.equal(commands[0].voice, path.join(root, "voice"));
  assert.equal("output" in commands[0], false);
  assert.equal("url" in commands[0], false);
  listener.stop(OTHER);
  assert.equal(listener.session, SESSION);
  assert.equal(children[0].killed, false);
  listener.stop(SESSION);
  assert.equal(listener.session, null);
  assert.equal(children[0].killed, true);
  await listener.start(SESSION, { authenticated: true });
  listener.stopAll();
  assert.equal(listener.session, null);
  assert.equal(children[1].killed, true);
});

test("active helper transcripts are forwarded and stale sessions are dropped", async (t) => {
  const root = tempDir(t);
  writeVoiceTree(root);
  const events = [];
  let child;
  const listener = new WakeListener({
    resources: root,
    emit: (value) => events.push(value),
    spawn: () => {
      child = fakeChild();
      child.stdin.on("data", (chunk) => {
        const value = JSON.parse(String(chunk).trim().split("\n")[0]);
        if (value.op === "start")
          child.stdout.write(
            JSON.stringify({ type: "wakeStarted", session: value.session }) +
              "\n",
          );
      });
      return child;
    },
  });
  await listener.start(SESSION, { authenticated: true });
  child.stdout.write(
    JSON.stringify({ type: "wakePartial", session: SESSION, text: "你" }) +
      "\n" +
      JSON.stringify({ type: "wakeFinal", session: SESSION, text: "你好" }) +
      "\n" +
      JSON.stringify({ type: "wakePartial", session: OTHER, text: "旧会话" }) +
      "\n" +
      JSON.stringify({ type: "pcm", session: SESSION, data: "AAAA" }) +
      "\n",
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(events, [
    { type: "wakePartial", contextKey: SESSION, text: "你" },
    { type: "wakeFinal", contextKey: SESSION, text: "你好" },
  ]);
  listener.stopAll();
});
