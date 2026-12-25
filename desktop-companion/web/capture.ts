export type CaptureLocale = "zh" | "en";
export type Rect = { x: number; y: number; width: number; height: number };
export type CaptureIdentity = {
  owner: string | null;
  board: string;
  conversationId: string;
  agentId: string;
};
export type SensitiveWindow = {
  owner?: string;
  title?: string;
  bundleId?: string;
  processName?: string;
};

const COPY = {
  zh: {
    button: "框选截图提问",
    title: "截图预览",
    hint: "拖动绘制遮挡矩形，可画多个。确认后只添加遮挡后的图片。",
    reset: "重置遮挡",
    cancel: "取消",
    confirm: "确认并添加",
    capturing: "正在框选截图…",
    needNative: "请在哆啦桌宠中使用框选截图。",
    failed: "截图未完成，请检查屏幕录制权限后重试。",
  },
  en: {
    button: "Capture region to ask",
    title: "Screenshot preview",
    hint: "Drag to draw solid redaction boxes. Only the redacted image is added.",
    reset: "Reset redaction",
    cancel: "Cancel",
    confirm: "Add redacted image",
    capturing: "Selecting a screen region…",
    needNative: "Open the Dora companion to capture a screen region.",
    failed: "Screenshot did not finish. Check screen recording permission and retry.",
  },
} as const;

const SENSITIVE =
  /1password|bitwarden|lastpass|dashlane|keepass|enpass|roboform|keeper|nordpass|keychain access|\bpasswords\b|windows security|credential manager|密码管理|钥匙串/i;

export function captureLocale(
  language = globalThis.navigator?.language ?? "zh-CN",
): CaptureLocale {
  return language.toLowerCase().startsWith("en") ? "en" : "zh";
}

export function captureCopy(locale: CaptureLocale = captureLocale()) {
  return COPY[locale];
}

export function isSensitiveWindow(window: SensitiveWindow): boolean {
  return [window.owner, window.title, window.bundleId, window.processName]
    .filter((value): value is string => !!value)
    .some((value) => SENSITIVE.test(value));
}

export function clampRect(rect: Rect, width: number, height: number): Rect {
  const x1 = Math.max(0, Math.min(width, rect.x));
  const y1 = Math.max(0, Math.min(height, rect.y));
  const x2 = Math.max(0, Math.min(width, rect.x + rect.width));
  const y2 = Math.max(0, Math.min(height, rect.y + rect.height));
  return {
    x: Math.min(x1, x2),
    y: Math.min(y1, y2),
    width: Math.abs(x2 - x1),
    height: Math.abs(y2 - y1),
  };
}

export function nextRedaction(
  current: Rect[],
  rect: Rect,
  width: number,
  height: number,
): Rect[] | null {
  const clamped = clampRect(rect, width, height);
  if (clamped.width < 4 || clamped.height < 4) return null;
  return [...current, clamped];
}

export function applySolidRedactions(
  pixels: Uint8ClampedArray,
  width: number,
  height: number,
  rects: Rect[],
  color: [number, number, number, number] = [17, 17, 17, 255],
): Uint8ClampedArray {
  const next = new Uint8ClampedArray(pixels);
  for (const rect of rects) {
    const area = clampRect(rect, width, height);
    const x0 = Math.round(area.x);
    const y0 = Math.round(area.y);
    const x1 = Math.round(area.x + area.width);
    const y1 = Math.round(area.y + area.height);
    for (let y = y0; y < y1; y++) {
      for (let x = x0; x < x1; x++) {
        const i = (y * width + x) * 4;
        next[i] = color[0];
        next[i + 1] = color[1];
        next[i + 2] = color[2];
        next[i + 3] = color[3];
      }
    }
  }
  return next;
}

export function createCaptureSession(identity: CaptureIdentity): CaptureIdentity {
  return { ...identity };
}

export function shouldDiscardCapture(
  session: CaptureIdentity,
  current: CaptureIdentity | null,
): boolean {
  if (!current) return true;
  return (
    session.owner !== current.owner ||
    session.board !== current.board ||
    session.conversationId !== current.conversationId ||
    session.agentId !== current.agentId
  );
}

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (const value of bytes) {
    crc ^= value;
    for (let i = 0; i < 8; i++)
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type: string, data: Uint8Array): Uint8Array {
  const chunk = new Uint8Array(12 + data.length);
  const view = new DataView(chunk.buffer);
  view.setUint32(0, data.length);
  chunk[4] = type.charCodeAt(0);
  chunk[5] = type.charCodeAt(1);
  chunk[6] = type.charCodeAt(2);
  chunk[7] = type.charCodeAt(3);
  chunk.set(data, 8);
  view.setUint32(8 + data.length, crc32(chunk.subarray(4, 8 + data.length)));
  return chunk;
}

function deflateStore(data: Uint8Array): Uint8Array {
  const blocks: number[] = [0x78, 0x01];
  for (let offset = 0; offset < data.length; offset += 65535) {
    const slice = data.subarray(offset, Math.min(data.length, offset + 65535));
    const last = offset + 65535 >= data.length ? 1 : 0;
    blocks.push(last, slice.length & 255, slice.length >> 8, ~slice.length & 255, (~slice.length >> 8) & 255);
    for (const value of slice) blocks.push(value);
  }
  let a = 1,
    b = 0;
  for (const value of data) {
    a = (a + value) % 65521;
    b = (b + a) % 65521;
  }
  const adler = ((b << 16) | a) >>> 0;
  blocks.push(adler >>> 24, (adler >>> 16) & 255, (adler >>> 8) & 255, adler & 255);
  return Uint8Array.from(blocks);
}

export function encodePng(
  pixels: Uint8ClampedArray,
  width: number,
  height: number,
): Uint8Array {
  const raw = new Uint8Array((width * 4 + 1) * height);
  for (let y = 0; y < height; y++) {
    raw[y * (width * 4 + 1)] = 0;
    raw.set(pixels.subarray(y * width * 4, (y + 1) * width * 4), y * (width * 4 + 1) + 1);
  }
  const ihdr = new Uint8Array(13);
  const view = new DataView(ihdr.buffer);
  view.setUint32(0, width);
  view.setUint32(4, height);
  ihdr[8] = 8;
  ihdr[9] = 6;
  const parts = [
    Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", deflateStore(raw)),
    pngChunk("IEND", new Uint8Array()),
  ];
  const size = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(size);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

export function captureFileFromPixels(
  pixels: Uint8ClampedArray,
  width: number,
  height: number,
  mime = "image/png",
): File {
  const bytes = encodePng(pixels, width, height);
  return new File([bytes], `dora-capture-${Date.now()}.png`, { type: mime });
}

export function decodeCaptureImage(base64: string, mimeType: string): string {
  if (!/^image\/(png|jpeg|webp)$/.test(mimeType))
    throw new Error(captureCopy().failed);
  if (!/^[a-z0-9+/]+=*$/i.test(base64) || base64.length > 17 * 1024 * 1024)
    throw new Error(captureCopy().failed);
  return `data:${mimeType};base64,${base64}`;
}
