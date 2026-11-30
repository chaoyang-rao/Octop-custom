const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { Engine } = require("../engine.cjs");

async function preparedRuntime(t) {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), "dora-activation-"));
  t.after(() => fs.rm(home, { recursive: true, force: true }));
  const stage = path.join(home, "staged");
  const cache = path.join(home, "active");
  await fs.mkdir(stage);
  await fs.writeFile(path.join(stage, ".ready"), "verified-runtime");
  await fs.writeFile(path.join(stage, "payload"), "prepared engine");
  return { stage, cache, engine: new Engine("resources", home, () => {}) };
}

for (const code of ["EPERM", "EBUSY"])
  test(`keeps the prepared runtime intact while a temporary ${code} clears`, async (t) => {
    const { stage, cache, engine } = await preparedRuntime(t);
    const rename = fs.rename;
    let calls = 0;
    t.mock.method(fs, "rename", async (...args) => {
      if (calls++ === 0)
        throw Object.assign(new Error("directory held open"), { code });
      return rename(...args);
    });
    const activation = engine.activateRuntime(stage, cache);
    await new Promise(setImmediate);
    assert.equal(
      await fs.readFile(path.join(stage, "payload"), "utf8"),
      "prepared engine",
    );
    await assert.rejects(fs.access(cache), { code: "ENOENT" });
    await activation;
    assert.equal(
      await fs.readFile(path.join(cache, ".ready"), "utf8"),
      "verified-runtime",
    );
    assert.equal(
      await fs.readFile(path.join(cache, "payload"), "utf8"),
      "prepared engine",
    );
    await assert.rejects(fs.access(stage), { code: "ENOENT" });
  });

test("propagates non-lock failures immediately without publishing or deleting the runtime", async (t) => {
  const { stage, cache, engine } = await preparedRuntime(t);
  const failure = Object.assign(new Error("invalid destination"), {
    code: "EINVAL",
  });
  let calls = 0;
  t.mock.method(fs, "rename", async () => {
    calls++;
    throw failure;
  });
  await assert.rejects(
    engine.activateRuntime(stage, cache),
    (error) => error === failure,
  );
  assert.equal(calls, 1);
  assert.equal(
    await fs.readFile(path.join(stage, ".ready"), "utf8"),
    "verified-runtime",
  );
  await assert.rejects(fs.access(cache), { code: "ENOENT" });
});

test(
  "stops retrying a persistent lock and preserves the original error and prepared files",
  { timeout: 1000 },
  async (t) => {
    const { stage, cache, engine } = await preparedRuntime(t);
    const failure = Object.assign(new Error("directory remains held"), {
      code: "EPERM",
    });
    let calls = 0;
    t.mock.method(fs, "rename", async () => {
      calls++;
      throw failure;
    });
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const rejected = assert.rejects(
      engine.activateRuntime(stage, cache),
      (error) => error === failure,
    );
    for (let i = 0; i < 12; i++) {
      await new Promise(setImmediate);
      t.mock.timers.runAll();
    }
    await rejected;
    assert.ok(calls > 1 && calls <= 10);
    assert.equal(
      await fs.readFile(path.join(stage, "payload"), "utf8"),
      "prepared engine",
    );
    await assert.rejects(fs.access(cache), { code: "ENOENT" });
  },
);
