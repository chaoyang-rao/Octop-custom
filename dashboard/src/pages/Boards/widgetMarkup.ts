import { parseFragment, type DefaultTreeAdapterTypes } from "parse5";

// Never parse guest HTML in the application document. Transfer only a bounded
// tree of presentational elements to the isolated display frame.
export type WidgetNode =
  | string
  | {
      tag: string;
      svg: boolean;
      attrs: [string, string][];
      children: WidgetNode[];
    };

function names(value: string) {
  return new Set(value.split(/\s+/));
}
const htmlTags = names(
  "div span p b i strong em small u s sub sup del ins br hr ol ul li header footer main aside section article nav figure figcaption h1 h2 h3 h4 h5 h6 pre code blockquote time label mark details summary dl dt dd table thead tbody tfoot tr th td caption col colgroup progress meter button select option optgroup style",
);
const svgTags = names(
  "svg g title desc path rect circle ellipse line polygon polyline text tspan defs linearGradient radialGradient stop clipPath mask pattern marker style",
);
const shared = names(
  "id class style title role tabindex dir lang hidden data-table data-row data-col data-action data-value",
);
const htmlAttrs = names(
  "disabled selected value open label min max low high optimum colspan rowspan scope",
);
const svgAttrs = names(
  "xmlns viewBox preserveAspectRatio x y x1 x2 y1 y2 dx dy cx cy rx ry r d pathLength points width height fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin stroke-dasharray stroke-dashoffset stroke-miterlimit opacity vector-effect transform text-anchor dominant-baseline alignment-baseline baseline-shift font-size font-family font-style font-weight letter-spacing textLength lengthAdjust offset stop-color stop-opacity gradientUnits gradientTransform fx fy clip-path clip-rule mask maskUnits patternUnits patternTransform marker-start marker-mid marker-end markerWidth markerHeight orient refX refY color shape-rendering pointer-events",
);

// Allow local SVG paint servers such as url(#gradient). The frame CSP independently blocks fetches.
function externalStyle(value: string) {
  return /@import|url\(\s*(?!#|['"]#)/i.test(value);
}

export function parseWidgetMarkup(html: string): WidgetNode[] {
  let count = 0;
  let visible = false;
  function convert(
    node: DefaultTreeAdapterTypes.ChildNode,
    depth: number,
  ): WidgetNode[] {
    if (depth > 64 || ++count > 12000) throw new Error("render");
    if ("value" in node) return [node.value];
    if (!("tagName" in node)) return [];
    const tag = node.tagName;
    const svg = node.namespaceURI === "http://www.w3.org/2000/svg";
    if (!(svg ? svgTags : htmlTags).has(tag)) throw new Error("render");
    if (tag !== "style") visible = true;
    if (
      tag === "style" &&
      node.childNodes.some(
        (child) => "value" in child && externalStyle(child.value),
      )
    )
      throw new Error("render");
    const attrs: [string, string][] = [];
    for (const { name, value, prefix } of node.attrs) {
      if (prefix || name === "xmlns") continue;
      if (name === "style" && externalStyle(value)) throw new Error("render");
      if (
        /^on/i.test(name) ||
        ["href", "src", "srcdoc", "action", "formaction"].includes(name)
      )
        throw new Error("render");
      if (
        shared.has(name) ||
        /^aria-[a-z-]+$/.test(name) ||
        (svg ? svgAttrs : htmlAttrs).has(name)
      )
        attrs.push([name, value]);
    }
    const children = node.childNodes.flatMap((child) =>
      convert(child, depth + 1),
    );
    return [{ tag, svg, attrs, children }];
  }
  const nodes = parseFragment(html).childNodes.flatMap((child) =>
    convert(child, 0),
  );
  if (!visible && !nodes.some((n) => typeof n === "string" && n.trim()))
    throw new Error("render");
  return nodes;
}
