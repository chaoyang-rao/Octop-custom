import assert from "node:assert/strict";
import test from "node:test";
import {
  applySolidRedactions,
  captureCopy,
  captureFileFromPixels,
  captureLocale,
  clampRect,
  createCaptureSession,
  isSensitiveWindow,
  nextRedaction,
  shouldDiscardCapture,
} from "../web/capture.ts";

test("capture copy follows Chinese and English locales", () => {
  assert.equal(captureLocale("zh-CN"), "zh");
  assert.equal(captureLocale("en-US"), "en");
  assert.equal(captureCopy("zh").confirm, "确认并添加");
  assert.equal(captureCopy("en").confirm, "Add redacted image");
  assert.equal(captureCopy("en").cancel, "Cancel");
});

test("password managers and credential windows are treated as sensitive", () => {
  assert.equal(
    isSensitiveWindow({ owner: "1Password", title: "1Password" }),
    true,
  );
  assert.equal(
    isSensitiveWindow({
      bundleId: "com.bitwarden.desktop",
      owner: "Bitwarden",
    }),
    true,
  );
  assert.equal(
    isSensitiveWindow({ processName: "KeePassXC", title: "Database" }),
    true,
  );
  assert.equal(
    isSensitiveWindow({ owner: "Safari", title: "Octop 文档" }),
    false,
  );
});

test("redaction rectangles stay inside the image and ignore tiny drags", () => {
  assert.deepEqual(clampRect({ x: -8, y: 4, width: 40, height: 20 }, 30, 16), {
    x: 0,
    y: 4,
    width: 30,
    height: 12,
  });
  assert.equal(
    nextRedaction([], { x: 2, y: 2, width: 2, height: 2 }, 100, 80),
    null,
  );
  const added = nextRedaction(
    [],
    { x: 10, y: 12, width: 20, height: 16 },
    100,
    80,
  );
  assert.deepEqual(added, [{ x: 10, y: 12, width: 20, height: 16 }]);
});

test("solid redaction paints opaque pixels and leaves the original buffer unused", () => {
  const width = 4;
  const height = 2;
  const original = new Uint8ClampedArray(width * height * 4).fill(200);
  const painted = applySolidRedactions(
    original,
    width,
    height,
    [{ x: 1, y: 0, width: 2, height: 1 }],
    [0, 0, 0, 255],
  );
  assert.equal(painted[0], 200);
  assert.equal(painted[4], 0);
  assert.equal(painted[5], 0);
  assert.equal(painted[6], 0);
  assert.equal(painted[7], 255);
  assert.equal(original[4], 200);
});

test("confirm builds a new PNG file and never reuses the original capture name", () => {
  const pixels = new Uint8ClampedArray([0, 0, 0, 255, 255, 0, 0, 255]);
  const file = captureFileFromPixels(pixels, 2, 1, "image/png");
  assert.equal(file.name.startsWith("dora-capture-"), true);
  assert.equal(file.name.endsWith(".png"), true);
  assert.equal(file.type, "image/png");
  assert.equal(file.name.includes("original"), false);
});

test("capture preview is discarded after cancel, account, session or expert change", () => {
  const session = createCaptureSession({
    owner: "octop-companion:v1:scope:7",
    board: "aftersales",
    conversationId: "c1",
    agentId: "expert-a",
  });
  assert.equal(
    shouldDiscardCapture(session, {
      owner: "octop-companion:v1:scope:7",
      board: "aftersales",
      conversationId: "c1",
      agentId: "expert-a",
    }),
    false,
  );
  assert.equal(
    shouldDiscardCapture(session, {
      owner: "octop-companion:v1:scope:8",
      board: "aftersales",
      conversationId: "c1",
      agentId: "expert-a",
    }),
    true,
  );
  assert.equal(
    shouldDiscardCapture(session, {
      owner: "octop-companion:v1:scope:7",
      board: "aftersales",
      conversationId: "c2",
      agentId: "expert-a",
    }),
    true,
  );
  assert.equal(
    shouldDiscardCapture(session, {
      owner: "octop-companion:v1:scope:7",
      board: "aftersales",
      conversationId: "c1",
      agentId: "expert-b",
    }),
    true,
  );
  assert.equal(shouldDiscardCapture(session, null), true);
});
