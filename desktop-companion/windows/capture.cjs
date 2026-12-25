"use strict";
const { spawn } = require("node:child_process");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");

const SENSITIVE =
  /1password|bitwarden|lastpass|dashlane|keepass|enpass|roboform|keeper|nordpass|credential|密码管理/i;

function isSensitiveWindow(window) {
  return [window?.processName, window?.title, window?.owner]
    .filter(Boolean)
    .some((value) => SENSITIVE.test(String(value)));
}

function clipboardImageChanged(before, after) {
  const next = after ? Buffer.from(after) : Buffer.alloc(0);
  if (!next.length) return false;
  if (!before || !Buffer.from(before).length) return true;
  return Buffer.compare(Buffer.from(before), next) !== 0;
}

function unionDisplays(displays) {
  const left = Math.min(...displays.map((d) => d.bounds.x));
  const top = Math.min(...displays.map((d) => d.bounds.y));
  const right = Math.max(...displays.map((d) => d.bounds.x + d.bounds.width));
  const bottom = Math.max(...displays.map((d) => d.bounds.y + d.bounds.height));
  return { x: left, y: top, width: right - left, height: bottom - top };
}

function physicalRect(rect, display) {
  const scale = display.scaleFactor || 1;
  return {
    x: Math.round(rect.x * scale),
    y: Math.round(rect.y * scale),
    width: Math.max(1, Math.round(rect.width * scale)),
    height: Math.max(1, Math.round(rect.height * scale)),
  };
}

function cropFromDisplays(rect, displays) {
  const cx = rect.x + rect.width / 2;
  const cy = rect.y + rect.height / 2;
  const display =
    displays.find(
      (item) =>
        cx >= item.bounds.x &&
        cy >= item.bounds.y &&
        cx < item.bounds.x + item.bounds.width &&
        cy < item.bounds.y + item.bounds.height,
    ) || displays[0];
  const local = {
    x: Math.max(0, rect.x - display.bounds.x),
    y: Math.max(0, rect.y - display.bounds.y),
    width: Math.min(rect.width, display.bounds.width),
    height: Math.min(rect.height, display.bounds.height),
  };
  return { displayId: display.id, display, physical: physicalRect(local, display) };
}

async function privateCaptureDir(root = os.tmpdir()) {
  return fs.mkdtemp(path.join(root, "octop-companion-capture-"));
}

async function removeCaptureDir(directory) {
  if (directory) await fs.rm(directory, { recursive: true, force: true });
}

function listWindows() {
  return new Promise((resolve, reject) => {
    const script = `
Add-Type @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class DoraWindows {
  public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr lp);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int max);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
}
"@
$items = New-Object System.Collections.Generic.List[string]
[DoraWindows]::EnumWindows({
  param($hwnd, $lp)
  if (-not [DoraWindows]::IsWindowVisible($hwnd)) { return $true }
  $text = New-Object System.Text.StringBuilder 512
  [void][DoraWindows]::GetWindowText($hwnd, $text, $text.Capacity)
  $pid = 0
  [void][DoraWindows]::GetWindowThreadProcessId($hwnd, [ref]$pid)
  $name = ""
  try { $name = (Get-Process -Id $pid -ErrorAction Stop).ProcessName } catch {}
  $items.Add(($name + "|" + $text.ToString()))
  return $true
}, [IntPtr]::Zero) | Out-Null
$items
`;
    const child = spawn(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-Command", script],
      { windowsHide: true },
    );
    let out = "";
    let err = "";
    child.stdout.on("data", (chunk) => {
      out += chunk;
    });
    child.stderr.on("data", (chunk) => {
      err += chunk;
    });
    child.on("error", reject);
    child.on("exit", (code) => {
      if (code !== 0) reject(new Error(err || "无法检查当前窗口。"));
      else
        resolve(
          out
            .split(/\r?\n/)
            .map((line) => line.trim())
            .filter(Boolean)
            .map((line) => {
              const cut = line.indexOf("|");
              return {
                processName: cut >= 0 ? line.slice(0, cut) : line,
                title: cut >= 0 ? line.slice(cut + 1) : "",
              };
            }),
        );
    });
  });
}

async function assertNoSensitiveWindows() {
  if (process.platform !== "win32") return;
  const windows = await listWindows();
  if (windows.some(isSensitiveWindow))
    throw new Error("检测到密码管理器等敏感窗口，已禁止截图。请先关闭或隐藏后再试。");
}

function wait(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function captureWithOverlay({ BrowserWindow, desktopCapturer, screen, hide, restore }) {
  const displays = screen.getAllDisplays();
  const union = unionDisplays(displays);
  const overlay = new BrowserWindow({
    ...union,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    resizable: false,
    movable: false,
    fullscreenable: false,
    hasShadow: false,
    webPreferences: {
      preload: path.join(__dirname, "capture-preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  overlay.setAlwaysOnTop(true, "screen-saver");
  overlay.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  hide();
  await overlay.loadFile(path.join(__dirname, "capture.html"));
  overlay.show();
  overlay.focus();
  const selection = await new Promise((resolve) => {
    const { ipcMain } = require("electron");
    const finish = (value) => {
      ipcMain.removeListener("companion-capture-done", onDone);
      resolve(value);
    };
    const onDone = (event, value) => {
      if (event.sender !== overlay.webContents) return;
      finish(value);
    };
    ipcMain.on("companion-capture-done", onDone);
    overlay.on("closed", () => finish(null));
  });
  if (!overlay.isDestroyed()) overlay.close();
  if (!selection || selection.cancelled) {
    restore();
    return { cancelled: true };
  }
  await wait(80);
  const sources = await desktopCapturer.getSources({
    types: ["screen"],
    thumbnailSize: {
      width: Math.round(Math.max(...displays.map((d) => d.size.width * d.scaleFactor))),
      height: Math.round(Math.max(...displays.map((d) => d.size.height * d.scaleFactor))),
    },
  });
  if (!sources.length) {
    restore();
    throw new Error("无法读取屏幕画面，请检查系统截图权限后重试。");
  }
  const dipRect = {
    x: union.x + selection.x,
    y: union.y + selection.y,
    width: selection.width,
    height: selection.height,
  };
  const crop = cropFromDisplays(dipRect, displays);
  const source =
    sources.find((item) => String(item.display_id) === String(crop.displayId)) ||
    sources[0];
  const image = source.thumbnail;
  if (image.isEmpty()) {
    restore();
    throw new Error("截图失败，请重试。");
  }
  const thumb = image.getSize();
  const expectedWidth = Math.max(
    1,
    Math.round(crop.display.size.width * (crop.display.scaleFactor || 1)),
  );
  const expectedHeight = Math.max(
    1,
    Math.round(crop.display.size.height * (crop.display.scaleFactor || 1)),
  );
  const cropped = image.crop({
    x: Math.round((crop.physical.x * thumb.width) / expectedWidth),
    y: Math.round((crop.physical.y * thumb.height) / expectedHeight),
    width: Math.max(
      1,
      Math.round((crop.physical.width * thumb.width) / expectedWidth),
    ),
    height: Math.max(
      1,
      Math.round((crop.physical.height * thumb.height) / expectedHeight),
    ),
  });
  restore();
  const png = cropped.toPNG();
  const size = cropped.getSize();
  return {
    mimeType: "image/png",
    base64: png.toString("base64"),
    width: size.width,
    height: size.height,
  };
}

async function captureWithSystemSnip({ clipboard, hide, restore }) {
  const before = clipboard.readImage();
  const previous = before.isEmpty() ? null : before.toPNG();
  hide();
  const child = spawn("explorer.exe", ["ms-screenclip:"], {
    windowsHide: true,
    detached: true,
    stdio: "ignore",
  });
  child.unref();
  const started = Date.now();
  let latest = previous;
  while (Date.now() - started < 120000) {
    await wait(250);
    const image = clipboard.readImage();
    const bytes = image.isEmpty() ? Buffer.alloc(0) : image.toPNG();
    if (clipboardImageChanged(previous, bytes)) {
      latest = bytes;
      break;
    }
  }
  restore();
  if (!clipboardImageChanged(previous, latest))
    return { cancelled: true };
  const image = clipboard.readImage();
  const size = image.getSize();
  return {
    mimeType: "image/png",
    base64: Buffer.from(latest).toString("base64"),
    width: size.width,
    height: size.height,
  };
}

async function captureRegion(options) {
  await assertNoSensitiveWindows();
  const directory = await privateCaptureDir();
  try {
    try {
      return await captureWithOverlay(options);
    } catch (error) {
      if (process.platform === "win32")
        return await captureWithSystemSnip(options);
      throw error;
    }
  } finally {
    await removeCaptureDir(directory);
  }
}

module.exports = {
  captureRegion,
  clipboardImageChanged,
  cropFromDisplays,
  isSensitiveWindow,
  physicalRect,
  privateCaptureDir,
  removeCaptureDir,
  unionDisplays,
};
