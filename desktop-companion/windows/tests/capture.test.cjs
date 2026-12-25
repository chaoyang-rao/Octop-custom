const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const {
  clipboardImageChanged,
  cropFromDisplays,
  isSensitiveWindow,
  physicalRect,
  privateCaptureDir,
  removeCaptureDir,
  unionDisplays,
} = require("../capture.cjs");

test("stale clipboard images are rejected after a cancelled or empty snip", () => {
  const previous = Buffer.from("old-clipboard-png");
  assert.equal(clipboardImageChanged(previous, previous), false);
  assert.equal(clipboardImageChanged(previous, Buffer.from("old-clipboard-png")), false);
  assert.equal(clipboardImageChanged(previous, Buffer.from("fresh-snip")), true);
  assert.equal(clipboardImageChanged(previous, Buffer.alloc(0)), false);
  assert.equal(clipboardImageChanged(null, Buffer.from("fresh-snip")), true);
});

test("Windows password manager windows stay blocked from capture", () => {
  assert.equal(isSensitiveWindow({ processName: "1Password.exe" }), true);
  assert.equal(isSensitiveWindow({ processName: "Bitwarden.exe" }), true);
  assert.equal(
    isSensitiveWindow({ processName: "chrome.exe", title: "Inbox" }),
    false,
  );
});

test("region crop respects mixed display scale factors", () => {
  const displays = [
    {
      id: 1,
      bounds: { x: 0, y: 0, width: 1440, height: 900 },
      scaleFactor: 2,
      size: { width: 1440, height: 900 },
    },
    {
      id: 2,
      bounds: { x: 1440, y: 0, width: 1920, height: 1080 },
      scaleFactor: 1,
      size: { width: 1920, height: 1080 },
    },
  ];
  assert.deepEqual(unionDisplays(displays), {
    x: 0,
    y: 0,
    width: 3360,
    height: 1080,
  });
  assert.deepEqual(
    physicalRect({ x: 10, y: 20, width: 30, height: 40 }, displays[0]),
    { x: 20, y: 40, width: 60, height: 80 },
  );
  const crop = cropFromDisplays(
    { x: 1450, y: 10, width: 100, height: 50 },
    displays,
  );
  assert.equal(crop.displayId, 2);
  assert.deepEqual(crop.physical, { x: 10, y: 10, width: 100, height: 50 });
});

test("private capture directories are removed after cancel", async () => {
  const dir = await privateCaptureDir(os.tmpdir());
  await fs.writeFile(path.join(dir, "partial.png"), "nope");
  await removeCaptureDir(dir);
  await assert.rejects(() => fs.stat(dir));
});
