/**
 * ConnectorCard.test.tsx — catalog card title ellipsis (issue #626 follow-up).
 *
 * What we cover:
 *   - catalog titles render via Typography ellipsis so a truncated name
 *     shows the full text on hover (same hook-class approach as
 *     ConnectorInstanceCard.test.tsx; jsdom cannot measure truncation)
 */

import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import type { ConnectorCatalogEntry } from "../../../api/modules/connectors";
import { ConnectorCard } from "./ConnectorCard";

const LONG_NAME =
  "一个名称特别长的内置连接器用于验证目录卡片标题截断与悬停提示";

function makeEntry(
  overrides: Partial<ConnectorCatalogEntry> = {},
): ConnectorCatalogEntry {
  return {
    kind: "notion",
    name: LONG_NAME,
    description: "desc",
    auth_kind: "oauth",
    doc_url: "",
    icon: "",
    color: "#8c8c8c",
    phase: "available",
    mcp_mode: "gateway",
    category: "knowledge",
    ...overrides,
  };
}

describe("<ConnectorCard />", () => {
  it("blocks connection on an unsupported host", () => {
    const configure = vi.fn();
    const { container } = render(
      <ConnectorCard
        entry={makeEntry({ available_on_host: false })}
        onConfigure={configure}
      />,
    );
    const card = container.querySelector('[role="button"]')!;
    expect(card.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(card);
    fireEvent.keyDown(card, { key: "Enter" });
    expect(configure).not.toHaveBeenCalled();
  });

  it("keeps long catalog names ellipsis-enabled so hover shows the full name", () => {
    render(<ConnectorCard entry={makeEntry()} onConfigure={() => undefined} />);

    const title = screen.getByText(LONG_NAME);
    expect(title.className).toContain("typography-ellipsis");
  });

  it("uses the knowledge category icon for a known catalog connector", () => {
    const { container } = render(
      <ConnectorCard
        entry={makeEntry({
          kind: "openalex",
          name: "OpenAlex",
          icon: "openalex",
        })}
        onConfigure={() => undefined}
      />,
    );

    expect(
      container.querySelector('[data-octop-icon="BookOpen"]'),
    ).toBeTruthy();
    expect(container.querySelector("img")).toBeNull();
  });
});
