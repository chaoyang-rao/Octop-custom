import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  applyDesktopChrome,
  CHROME_END_PAD_ATTR,
  chromeEndPadValue,
  emitDesktopWindowAction,
  installDesktopWindowDrag,
  isDesktopShell,
  resolveDesktopChromeStyle,
  shouldArmDesktopDrag,
  titleRowEndPadding,
  WINDOW_CONTROLS_INSET,
  WINDOW_CONTROLS_SPACER_ATTR,
  windowControlsEndSpacerPx,
  DESKTOP_DRAG_REGION_CLASS,
  DOCK_WINDOW_CONTROLS_PAD_PX,
} from "./desktopChrome";

describe("desktopChrome", () => {
  afterEach(() => {
    applyDesktopChrome(null);
    delete document.documentElement.dataset.octopDragReady;
    vi.unstubAllGlobals();
  });

  it("is inactive when the Wails bridge is missing", () => {
    expect(isDesktopShell({} as Window)).toBe(false);
  });

  it("is active when Wails invoke is present", () => {
    expect(
      isDesktopShell({ _wails: { invoke: () => undefined } } as Window),
    ).toBe(true);
  });

  it("uses traffic-light chrome on macOS user agents", () => {
    expect(
      resolveDesktopChromeStyle(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15",
      ),
    ).toBe("mac");
  });

  it("distinguishes Windows and Linux caption placement", () => {
    expect(
      resolveDesktopChromeStyle(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
      ),
    ).toBe("windows");
    expect(
      resolveDesktopChromeStyle(
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
      ),
    ).toBe("linux");
  });

  it("reserves the right edge for Windows caption buttons", () => {
    expect(WINDOW_CONTROLS_INSET).toEqual({ mac: 0, linux: 0, windows: 150 });
    expect(titleRowEndPadding(32)).toContain("--window-controls-inset-end");
    expect(titleRowEndPadding(32)).toContain("32px");
    expect(CHROME_END_PAD_ATTR).toBe("data-octop-chrome-end-pad");
    expect(WINDOW_CONTROLS_SPACER_ATTR).toBe(
      "data-octop-window-controls-spacer",
    );
    expect(chromeEndPadValue(12)).toContain("--window-controls-inset-end");
    expect(chromeEndPadValue(12)).toContain("12px");
    expect(windowControlsEndSpacerPx("mac", true)).toBe(0);
    expect(windowControlsEndSpacerPx("windows", true)).toBe(150);
    expect(windowControlsEndSpacerPx("windows", false)).toBe(0);
    expect(
      windowControlsEndSpacerPx("mac", true, DOCK_WINDOW_CONTROLS_PAD_PX),
    ).toBe(0);
    expect(windowControlsEndSpacerPx("mac", false)).toBe(0);
    expect(windowControlsEndSpacerPx(null, true)).toBe(0);
  });

  it("keeps right-edge overlays within their surface padding", () => {
    const css = readFileSync(
      resolve(__dirname, "../styles/layout.css"),
      "utf8",
    );
    expect(css).toContain("[data-octop-chrome-end-pad]");
    expect(css).not.toContain("[data-dock-panel]");
    expect(css).toContain(".octop-drawer-right");
    expect(css).toMatch(/padding-inline-end:\s*max\(/);
  });

  it("exports a stable class for Wails title-bar dragging", () => {
    expect(DESKTOP_DRAG_REGION_CLASS).toBe("octop-desktop-drag");
  });

  it("writes the inset token on <html> and can clear it", () => {
    applyDesktopChrome("windows");
    expect(
      document.documentElement.style.getPropertyValue(
        "--window-controls-inset-end",
      ),
    ).toBe("150px");

    applyDesktopChrome("mac");
    expect(document.documentElement.dataset.octopDesktopChrome).toBe("mac");
    expect(
      document.documentElement.style.getPropertyValue(
        "--window-controls-inset-end",
      ),
    ).toBe(`${WINDOW_CONTROLS_INSET.mac}px`);

    applyDesktopChrome(null);
    expect(document.documentElement.dataset.octopDesktopChrome).toBeUndefined();
    expect(
      document.documentElement.style.getPropertyValue(
        "--window-controls-inset-end",
      ),
    ).toBe("");
  });

  it("emits Wails window actions through the existing event bridge", () => {
    const invoke = vi.fn();
    const emitted = emitDesktopWindowAction("minimise", {
      _wails: { invoke },
    } as Window);
    expect(emitted).toBe(true);
    expect(invoke).toHaveBeenCalledWith("wails:event:emit:desktop:minimise");
  });

  it("arms drag on --wails-draggable regions and the top chrome strip", () => {
    const region = document.createElement("div");
    region.style.setProperty("--wails-draggable", "drag");
    document.body.appendChild(region);
    const button = document.createElement("button");
    region.appendChild(button);
    const chrome = document.createElement("div");
    document.body.appendChild(chrome);

    expect(shouldArmDesktopDrag(mouseOn(region, 80))).toBe(true);
    expect(shouldArmDesktopDrag(mouseOn(button, 10))).toBe(false);
    expect(shouldArmDesktopDrag(mouseOn(chrome, 10))).toBe(true);
    expect(shouldArmDesktopDrag(mouseOn(chrome, 80))).toBe(false);

    region.remove();
    chrome.remove();
  });

  it("starts a Wails window drag after a move on an armed title-bar target", () => {
    const invoke = vi.fn();
    Object.defineProperty(window, "_wails", {
      configurable: true,
      value: { invoke },
    });
    expect(installDesktopWindowDrag()).toBe(true);
    expect(installDesktopWindowDrag()).toBe(false);

    const region = document.createElement("div");
    region.style.setProperty("--wails-draggable", "drag");
    document.body.appendChild(region);
    region.dispatchEvent(
      new MouseEvent("mousedown", {
        button: 0,
        clientY: 80,
        screenX: 40,
        screenY: 40,
        bubbles: true,
      }),
    );
    window.dispatchEvent(
      new MouseEvent("mousemove", {
        button: 0,
        screenX: 52,
        screenY: 48,
        bubbles: true,
      }),
    );
    expect(invoke).toHaveBeenCalledWith("wails:drag");

    region.dispatchEvent(
      new MouseEvent("dblclick", {
        button: 0,
        clientY: 80,
        bubbles: true,
      }),
    );
    expect(invoke).toHaveBeenCalledWith("wails:drag:doubleclick");
    region.remove();
    delete document.documentElement.dataset.octopDragReady;
    delete (window as Window & { _wails?: unknown })._wails;
  });
});

function mouseOn(
  target: Element,
  clientY: number,
): Pick<MouseEvent, "button" | "clientY" | "target"> {
  return { button: 0, clientY, target };
}
