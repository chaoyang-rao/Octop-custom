import { expect, it, vi } from "vitest";
import { parseWidgetMarkup } from "./widgetMarkup";
import { frameDocument } from "./widgetFrame";
import { generateWidgetCode } from "../../api/modules/boards";
import { request } from "../../api/request";
vi.mock("../../api/request", () => ({ request: vi.fn() }));

it("parses a presentation tree without treating escaped text as markup", () => {
  const nodes = parseWidgetMarkup(
    '<style>.mark { color: red }</style><svg viewBox="0 0 60 30"><path d="M1 0 L3 6" data-row="0" data-col="1"/></svg><button data-action="sort" data-value="asc">&lt;one&gt;</button>',
  );
  expect(nodes[1]).toMatchObject({
    tag: "svg",
    svg: true,
    children: [
      {
        tag: "path",
        attrs: [
          ["d", "M1 0 L3 6"],
          ["data-row", "0"],
          ["data-col", "1"],
        ],
      },
    ],
  });
  expect(nodes[2]).toMatchObject({ tag: "button", children: ["<one>"] });
});
it.each([
  "<script>noop()</script>",
  "<form></form>",
  "<iframe></iframe>",
  '<button onclick="noop()">bad</button>',
  '<a href="/x">more</a>',
  "<svg><foreignObject>bad</foreignObject></svg>",
  '<img src="/x">',
  "<style>body{}</style>",
  "<div>".repeat(100),
])("rejects non-display markup %s", (markup) => {
  expect(() => parseWidgetMarkup(markup)).toThrow();
});
it("keeps the display frame independent of guest markup and forbids connections", () => {
  const src = frameDocument();
  expect(src).not.toEqual(frameDocument());
  expect(src).toContain("default-src 'none'");
  expect(src).toContain("connect-src 'none'");
  expect(src).toContain("form-action 'none'");
  expect(src).not.toContain("innerHTML");
});
it("sends the schema and an optional source revision without table contents", async () => {
  await generateWidgetCode(
    "render",
    {
      id: "c",
      title: "sensitive title",
      scope: "sensitive scope",
      source: "private",
      columns: ["stage", "total"],
      rows: [["restricted", 732]],
      fetchedAt: "ts",
      warnings: [],
    },
    new AbortController().signal,
    "function render(){return 3}",
    "runtime:TypeError:2",
  );
  const body = JSON.parse(String(vi.mocked(request).mock.calls[0][1]?.body));
  expect(body).toEqual({
    prompt: "render",
    columns: ["stage", "total"],
    numeric: ["total"],
    previous: "function render(){return 3}",
    error: "runtime:TypeError:2",
  });
});

it("allows local SVG gradients while rejecting external styles", () => {
  expect(
    parseWidgetMarkup('<svg><rect fill="url(#blue)"/></svg>'),
  ).toHaveLength(1);
  expect(() =>
    parseWidgetMarkup(
      '<style>@import "https://example.invalid/theme.css";</style><p>Title</p>',
    ),
  ).toThrow();
  expect(() =>
    parseWidgetMarkup(
      '<div style="background:url(https://example.invalid/banner)">Test</div>',
    ),
  ).toThrow();
});
