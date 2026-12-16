import type { FocusEvent, PointerEvent } from "react";

// The outline runs in drawing order. Interior marks follow once the outline settles.
function glyph(outline: string, detail?: string) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      data-nav-glyph=""
    >
      <path d={outline} pathLength="1" data-nav-stroke="outline" />
      <path d={outline} pathLength="1" data-nav-stroke="tip" opacity="0" />
      {detail && <path d={detail} pathLength="1" data-nav-stroke="detail" />}
    </svg>
  );
}

export const sidebarNavIcons = {
  chat: glyph(
    "M5 16C3.7 14.7 3 13 3 11c0-4.4 3.7-7.5 9-7.5s9 3.1 9 7.5-3.7 7.5-9 7.5c-1 0-2-.1-2.9-.4L4 21l1-5Z",
    "M8 11h.2m3.7 0h.2m3.7 0h.2",
  ),
  boards: glyph(
    "M4 3.5h16a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1Z",
    "M3 9h18M10 9v11M14 17v-2m3 2v-5",
  ),
  conversations: glyph(
    "M7 18H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v1H9a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-2",
    "M11 11h6m-6 4h4",
  ),
  experts: glyph(
    "M3.5 20v-1c0-3 3.4-5.5 7.5-5.5s7.5 2.5 7.5 5.5v1h-15Z",
    "M11 12a3.8 3.8 0 1 0 0-7.6 3.8 3.8 0 0 0 0 7.6Zm8-8v6m-3-3h6",
  ),
  tasks: glyph("M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18Z", "M12 7v5l3.5 2"),
  taskQueue: glyph(
    "M8 5H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2V4a1.5 1.5 0 0 0-1.5-1.5h-5A1.5 1.5 0 0 0 8 4v3.5h8V5",
    "m8.5 13.5 2.5 2.5 4.5-5",
  ),
  tokenUsage: glyph("M2.5 15h4l3.1-7 4.2 10 3.2-7h4.5"),
  companion: glyph(
    "M4 11V4.5l5 3a14 14 0 0 1 6 0l5-3V11c.7 1.1 1 2.3 1 3.5 0 3.7-3.8 6.5-9 6.5s-9-2.8-9-6.5c0-1.2.3-2.4 1-3.5Z",
    "M8 13.5h.3m7.4 0h.3m-5.5 3 1.5 1 1.5-1",
  ),
  personalization: glyph(
    "M10 3c.9 4.3 2.7 6.1 7 7-4.3.9-6.1 2.7-7 7-.9-4.3-2.7-6.1-7-7 4.3-.9 6.1-2.7 7-7Z",
    "M18 14v6m-3-3h6",
  ),
  channels: glyph(
    "M5 16v-3h7V8v5h7v3",
    "M12 3a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5ZM5 16a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5Zm14 0a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5Z",
  ),
  connectors: glyph(
    "M8.5 3v5h-2v4a5.5 5.5 0 0 0 11 0V8h-2V3v5h-7",
    "M12 17.5V21",
  ),
  accountConnections: glyph(
    "M11 12a4.2 4.2 0 1 0-8.4 0 4.2 4.2 0 0 0 8.4 0h10v3v-3h-4v3",
  ),
  mobileAccess: glyph(
    "M9 2.5h6A2.5 2.5 0 0 1 17.5 5v14a2.5 2.5 0 0 1-2.5 2.5H9A2.5 2.5 0 0 1 6.5 19V5A2.5 2.5 0 0 1 9 2.5Z",
    "M10.5 17.5h3",
  ),
  skillPackages: glyph(
    "m12 2.5 9 5v9l-9 5-9-5v-9l9-5Z",
    "m3 7.5 9 5 9-5m-9 5v9m-4.5-16.5 9 5",
  ),
  knowledgeBases: glyph(
    "M4 6c0-2 3.6-3.5 8-3.5S20 4 20 6v12c0 2-3.6 3.5-8 3.5S4 20 4 18V6Z",
    "M4 6c0 2 3.6 3.5 8 3.5S20 8 20 6M4 12c0 2 3.6 3.5 8 3.5s8-1.5 8-3.5",
  ),
  bridge: glyph(
    "M6.5 19a4.5 4.5 0 1 1 .6-9A5.5 5.5 0 0 1 18 8.7a5.2 5.2 0 0 1-.7 10.3H6.5Z",
    "M9 13h6l-2-2m2 5H9l2 2",
  ),
  workbench: glyph(
    "M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z",
    "M10 3v18m0-11h11",
  ),
  remoteDesktop: glyph(
    "M5 4h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z",
    "M12 17v4m-4 0h8M3 13.5h18",
  ),
  acp: glyph("m4.5 6 6 6-6 6", "M13.5 18h6"),
  adminUsers: glyph(
    "M2.5 20v-1.5c0-2.8 2.9-4.5 6.5-4.5s6.5 1.7 6.5 4.5V20h-13Z",
    "M9 11.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7Zm7-7a3.5 3.5 0 0 1 0 7m1 2.5c2.8.3 4.5 1.9 4.5 4.5V20H18",
  ),
  models: glyph(
    "M7 4.5h10A2.5 2.5 0 0 1 19.5 7v10a2.5 2.5 0 0 1-2.5 2.5H7A2.5 2.5 0 0 1 4.5 17V7A2.5 2.5 0 0 1 7 4.5Z",
    "M9 9h6v6H9Zm0-7v2.5M15 2v2.5M9 19.5V22m6-2.5V22M2 9h2.5M2 15h2.5m15-6H22m-2.5 6H22",
  ),
  adminStorage: glyph(
    "M6.5 5h11a2 2 0 0 1 1.8 1.1l2.3 5a3.5 3.5 0 0 1 .4 1.6V17a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-4.3c0-.6.1-1.1.4-1.6l2.3-5A2 2 0 0 1 6.5 5Z",
    "M2 13h20m-5 3h.2m2.3 0h.2",
  ),
  adminPlugins: glyph(
    "M4 10V6a1.5 1.5 0 0 1 1.5-1.5H10V4a2 2 0 0 1 4 0v.5h4.5A1.5 1.5 0 0 1 20 6v4.5h.5a2 2 0 0 1 0 4H20V19a1.5 1.5 0 0 1-1.5 1.5H14V20a2 2 0 0 0-4 0v.5H5.5A1.5 1.5 0 0 1 4 19v-4h.5a2.5 2.5 0 0 0 0-5H4Z",
  ),
  adminSecurity: glyph(
    "M12 2.5c2.5 2 5.1 3 8 3.5v5.5c0 4.5-3 8-8 10-5-2-8-5.5-8-10V6c2.9-.5 5.5-1.5 8-3.5Z",
    "m8.5 11.5 2.5 2.5 4.5-5",
  ),
  adminAdvanced: glyph(
    "M3 8h10a2.5 2.5 0 1 1 5 0h3M3 16h3a2.5 2.5 0 1 1 5 0h10",
    "M13 8a2.5 2.5 0 0 0 5 0M6 16a2.5 2.5 0 0 0 5 0",
  ),
};

function playGlyph(button: HTMLButtonElement) {
  const icon = button.querySelector<SVGSVGElement>("[data-nav-glyph]");
  if (
    !icon ||
    icon.hasAttribute("data-nav-drawing") ||
    !window.matchMedia("(prefers-reduced-motion: no-preference)").matches
  ) {
    return;
  }

  // Let a quick pass over the rail finish drawing each touched icon once.
  icon.setAttribute("data-nav-drawing", "");
  const [animation] = icon.getAnimations();
  const finish = () => icon.removeAttribute("data-nav-drawing");
  if (animation) {
    void animation.finished.then(finish, finish);
  } else {
    finish();
  }
}

export function playNavGlyphOnPointer(event: PointerEvent<HTMLButtonElement>) {
  if (event.pointerType === "mouse") playGlyph(event.currentTarget);
}

export function playNavGlyphOnFocus(event: FocusEvent<HTMLButtonElement>) {
  if (event.currentTarget.matches(":focus-visible"))
    playGlyph(event.currentTarget);
}
