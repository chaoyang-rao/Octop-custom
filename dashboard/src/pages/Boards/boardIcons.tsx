import type { SVGProps } from "react";

type IconProps = Omit<SVGProps<SVGSVGElement>, "width" | "height"> & {
  size?: number;
};

function icon(
  size: number,
  rest: Omit<IconProps, "size">,
  children: JSX.Element,
) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...rest}
    >
      {children}
    </svg>
  );
}

/** Bento-grid arrangement icon for Auto Layout (replaces magic wand). */
export function AutoLayoutIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <rect x="3.5" y="3.5" width="7.2" height="7.2" rx="1.6" />
      <rect x="13.3" y="3.5" width="7.2" height="7.2" rx="1.6" />
      <rect x="3.5" y="13.3" width="17" height="7.2" rx="1.6" />
    </>,
  );
}

/** Minimal dialogue prompt icon (replaces sparkles on prompt/chat entrypoints). */
export function PromptIcon({ size = 16, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <path d="M5 5.5h14a1.5 1.5 0 0 1 1.5 1.5v8.5A1.5 1.5 0 0 1 19 17H9.5L5.5 20v-3H5a1.5 1.5 0 0 1-1.5-1.5V7A1.5 1.5 0 0 1 5 5.5Z" />
      <path d="M8 10h8M8 13.2h5" />
    </>,
  );
}

/** Architectural hash/figure icon for KPI metric cards. */
export function KpiIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <path d="M10 4.5 8 19.5M16 4.5l-2 15M4.5 9.5h15.5M4 14.5h15.5" />,
  );
}

/** Minimal geometric bar chart icon. */
export function BarIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <path d="M4 19.5h16" />
      <rect x="5.5" y="11" width="3" height="8.5" rx="0.9" />
      <rect x="10.5" y="5.5" width="3" height="14" rx="0.9" />
      <rect x="15.5" y="9" width="3" height="10.5" rx="0.9" />
    </>,
  );
}

/** Minimal trend polyline icon. */
export function LineIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <path d="M4 18.5h16" />
      <path d="M5 14.5l4.5-4.5 4 3 5.5-6.5" />
      <circle cx="19" cy="6.5" r="1.6" fill="currentColor" stroke="none" />
    </>,
  );
}

/** Minimal structured data grid icon. */
export function TableIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <rect x="3.5" y="4.5" width="17" height="15" rx="2" />
      <path d="M3.5 9.5h17M3.5 14.5h17M9.5 9.5v10" />
    </>,
  );
}

/** Minimal editorial memo icon. */
export function NoteIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <path d="M6 3.5h8.5L19 8v11.5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1Z" />
      <path d="M14.5 3.5V8H19M8.5 12h7M8.5 15.5h5" />
    </>,
  );
}

/** Structured report brief icon for analysis cards (replaces robot head). */
export function AnalysisIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <rect x="4" y="3.5" width="16" height="17" rx="2.2" />
      <path d="M8 8.5h8M8 12.2h4M8 16h2.5M14.2 16v-3.5M16.8 16v-5" />
    </>,
  );
}

/** Minimal action trigger icon. */
export function ActionIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <rect x="3.5" y="4.5" width="17" height="15" rx="2.4" />
      <path d="M10.2 9.2 15.2 12l-5 2.8V9.2Z" />
    </>,
  );
}

/** Modular component grid icon for custom widgets and smart-component menu. */
export function WidgetIcon({ size = 15, ...rest }: IconProps) {
  return icon(
    size,
    rest,
    <>
      <rect x="4" y="4" width="6.5" height="6.5" rx="1.5" />
      <rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5" />
      <rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5" />
      <path d="M13.5 16.75h6.5M16.75 13.5v6.5" />
    </>,
  );
}
