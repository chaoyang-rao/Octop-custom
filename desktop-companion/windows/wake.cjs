"use strict";
const fs = require("node:fs");
const path = require("node:path");
const readline = require("node:readline");
const { spawn } = require("node:child_process");

const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const START_TIMEOUT_MS = 15000;

function missingVoiceMessage() {
  return "离线语音组件缺失，无法开始监听。";
}
function validSession(value) {
  return typeof value === "string" && UUID.test(value);
}
function locateVoice(resources, extra = []) {
  const helper = path.join(resources, "DoraWake.exe");
  const directories = [
    path.join(resources, "voice"),
    resources,
    ...extra,
  ].filter(Boolean);
  if (!fs.existsSync(helper)) throw new Error(missingVoiceMessage());
  for (const directory of directories) {
    const library = path.join(directory, "libvosk.dll");
    const model = path.join(directory, "model");
    if (
      fs.existsSync(library) &&
      fs.existsSync(model) &&
      fs.statSync(model).isDirectory()
    )
      return { helper, library, model, directory };
  }
  throw new Error(missingVoiceMessage());
}
function mapHelperEvent(value, session) {
  if (!value || typeof value !== "object" || value.session !== session)
    return null;
  if (value.type === "wakePartial" || value.type === "wakeFinal") {
    if (typeof value.text !== "string") return null;
    return { type: value.type, contextKey: session, text: value.text };
  }
  if (value.type === "wakeError") {
    if (typeof value.error !== "string" || !value.error) return null;
    return { type: "wakeError", contextKey: session, error: value.error };
  }
  return null;
}
class WakeListener {
  constructor({
    resources,
    extra = [],
    emit,
    log = () => {},
    spawn: launch = spawn,
  }) {
    this.resources = resources;
    this.extra = extra;
    this.emit = emit;
    this.log = log;
    this.launch = launch;
    this.child = null;
    this.session = null;
    this.generation = 0;
  }
  assets() {
    return locateVoice(this.resources, this.extra);
  }
  command(value) {
    if (!this.child || !this.child.stdin.writable) return;
    this.child.stdin.write(JSON.stringify(value) + "\n");
  }
  attach(child, session, generation) {
    readline.createInterface({ input: child.stdout }).on("line", (line) => {
      if (this.child !== child || this.generation !== generation) return;
      let value;
      try {
        value = JSON.parse(line);
      } catch {
        return;
      }
      if (value?.type === "wakeStarted" && value.session === session) {
        child.started = true;
        child.startWait?.();
        return;
      }
      if (
        !child.started &&
        value?.type === "wakeError" &&
        value.session === session
      ) {
        child.startFail?.(
          new Error(value.error || "离线语音监听启动失败。"),
        );
        return;
      }
      const event = mapHelperEvent(value, session);
      if (event) this.emit(event);
    });
    child.stderr?.on("data", this.log);
    child.on("error", (error) => {
      if (this.child !== child || this.generation !== generation) return;
      child.startFail?.(error);
      this.emit({
        type: "wakeError",
        contextKey: session,
        error: error.message,
      });
    });
    child.once("exit", () => {
      if (this.child !== child || this.generation !== generation) return;
      this.child = null;
      this.session = null;
      child.startFail?.(new Error("离线语音监听已中断。"));
    });
  }
  waitUntilStarted(child) {
    if (child.started) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        cleanup();
        reject(new Error("离线语音监听启动超时。"));
      }, START_TIMEOUT_MS);
      const cleanup = () => {
        clearTimeout(timer);
        child.startWait = null;
        child.startFail = null;
      };
      child.startWait = () => {
        cleanup();
        resolve();
      };
      child.startFail = (error) => {
        cleanup();
        reject(error);
      };
    });
  }
  async start(session, { authenticated } = {}) {
    if (!authenticated) throw new Error("请先登录。");
    if (!validSession(session)) throw new Error("监听会话无效。");
    if (this.session === session && this.child) return true;
    const assets = this.assets();
    this.stopAll();
    const generation = ++this.generation;
    const child = this.launch(assets.helper, [], {
      windowsHide: true,
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.child = child;
    this.session = session;
    this.attach(child, session, generation);
    this.command({ op: "start", session, voice: assets.directory });
    try {
      await this.waitUntilStarted(child);
    } catch (error) {
      if (this.generation === generation) this.stopAll();
      throw error;
    }
    if (this.generation !== generation || this.session !== session)
      throw new Error("监听会话已变更。");
    return true;
  }
  stop(session) {
    if (!validSession(session)) throw new Error("监听会话无效。");
    if (this.session !== session) return true;
    this.stopAll();
    return true;
  }
  stopAll() {
    this.generation += 1;
    const child = this.child;
    const session = this.session;
    this.child = null;
    this.session = null;
    if (!child) return;
    try {
      if (session && child.stdin?.writable)
        child.stdin.write(JSON.stringify({ op: "stop", session }) + "\n");
    } catch {}
    try {
      child.stdin?.end();
    } catch {}
    try {
      child.kill();
    } catch {}
  }
}
module.exports = {
  validSession,
  locateVoice,
  missingVoiceMessage,
  mapHelperEvent,
  WakeListener,
};
