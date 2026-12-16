import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "antd";
import { beforeEach, afterEach, it, expect, vi } from "vitest";
import { request } from "../../api/request";
import type {
  BoardTemplate,
  TemplateCopy,
  TemplateLibrary,
} from "../../api/types/boardShares";
import Collaboration from "./Collaboration";
import { installTemplate } from "./boardSharing";
import type { Board, BoardState } from "./types";

vi.mock("../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../i18n", () => ({ default: { t: (key: string) => key } }));
vi.mock("../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 15, username: "board-user" }),
}));
vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

const board: Board = {
  id: "board",
  name: "After-sales",
  refreshMinutes: 15,
  cards: [
    {
      id: "personal",
      type: "note",
      width: 1,
      metrics: [],
      note: "personal note",
    },
    { id: "kpi", type: "kpi", width: 1, metrics: ["c_rate"], title: "Rate" },
    {
      id: "source",
      type: "line",
      width: 2,
      metrics: [],
      recipe: "sealed-query",
      title: "Daily",
    },
    {
      id: "action",
      type: "action",
      width: 1,
      metrics: [],
      smart: {
        prompt: "private",
        action: "automation",
        sourceIds: [],
        cronId: "run",
      },
    },
  ],
  page: { prompt: "prompt", code: "private script" },
};
const template: BoardTemplate = {
  id: "tpl",
  revision: 2,
  owner: "Lin",
  mine: true,
  name: "Shared",
  updated_at: 1736000000,
  audience: "selected",
  member_ids: [],
  card_count: 1,
  sources: ["aftersales-quality"],
};
const library: TemplateLibrary = {
  mode: "enterprise",
  templates: [template],
  members: [{ id: "u-31", name: "Lee" }],
};
const preview: TemplateCopy = {
  template,
  cards: [
    { type: "line", title: "Daily", metrics: [], width: 2, recipe: "my-query" },
  ],
  refreshMinutes: 15,
  missing_sources: [],
};
const key = "octop:boards:v1:15:board-user";
const fetch = vi.mocked(request);
const read = (): BoardState => JSON.parse(localStorage.getItem(key)!);
const label = (name: string) => "boards.sharing." + name;
const click = async (name: string) => {
  const element = await screen.findByText(label(name));
  await act(async () => {
    fireEvent.click(element);
  });
};
const body = (i: number) => JSON.parse(fetch.mock.calls[i][1]?.body as string);

function open(initialCardId?: string) {
  const onClose = vi.fn();
  render(
    <App>
      <Collaboration
        board={board}
        initialCardId={initialCardId}
        onClose={onClose}
      />
    </App>,
  );
  return onClose;
}

beforeEach(() => {
  const computed = window.getComputedStyle;
  const styles = vi
    .spyOn(window, "getComputedStyle")
    .mockImplementation((el) => computed(el));
  return () => void styles.mockRestore();
});
afterEach(() => {
  fetch.mockReset();
  localStorage.clear();
});

it("shares just the requested data card, defaults to private and restricts a revision to selected members", async () => {
  fetch
    .mockResolvedValueOnce({ ...library, templates: [] })
    .mockResolvedValueOnce({ template, skipped: 0 })
    .mockResolvedValueOnce({
      template: { ...template, revision: 3, member_ids: ["u-31"] },
      skipped: 0,
    })
    .mockResolvedValueOnce(undefined);
  open("source");
  expect(
    await screen.findByRole("radio", { name: label("private") }),
  ).toBeChecked();
  expect(screen.getAllByRole("checkbox")).toHaveLength(1);
  expect(fetch).toHaveBeenCalledTimes(1);
  await click("confirmPublish");
  await click("update");
  expect(fetch.mock.calls[1][0]).toBe("/boards/templates?local=false");
  expect(body(1)).toEqual({
    name: "Daily",
    audience: "selected",
    member_ids: [],
    refreshMinutes: 15,
    cards: [
      {
        type: "line",
        width: 2,
        title: "Daily",
        metrics: [],
        recipe: "sealed-query",
      },
    ],
  });
  fireEvent.click(screen.getByRole("radio", { name: label("selected") }));
  expect(
    screen.getByText(label("confirmUpdate")).closest("button"),
  ).toBeDisabled();
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label("members") }));
  fireEvent.click(await screen.findByText("Lee"));
  fireEvent.click(screen.getByRole("checkbox", { name: /Daily/ }));
  await click("confirmUpdate");
  expect(await screen.findByText("Shared · v3")).toBeVisible();
  expect(fetch.mock.calls[2][0]).toBe("/boards/templates/tpl?local=false");
  expect(fetch.mock.calls[2][1]?.method).toBe("PUT");
  expect(body(2)).toEqual({
    name: "Shared",
    audience: "selected",
    member_ids: ["u-31"],
    revision: 2,
    refreshMinutes: 15,
    cards: [{ type: "kpi", width: 1, title: "Rate", metrics: ["c_rate"] }],
  });
  await click("revoke");
  expect(fetch).toHaveBeenCalledTimes(3);
  const modal = await screen.findByText(label("revokeHint"));
  fireEvent.click(
    within(modal.closest(".ant-modal-content")!).getByText(label("revoke")),
  );
  await waitFor(() => expect(screen.queryByText("Shared · v3")).toBeNull());
  expect(fetch.mock.calls[3][0]).toBe(
    "/boards/templates/tpl?local=false&revision=3",
  );
  expect(fetch.mock.calls[3][1]?.method).toBe("DELETE");
});

it("requires an explicit local fallback and only saves a copy after reviewing re-bound queries", async () => {
  fetch
    .mockResolvedValueOnce({ mode: "unsupported", members: [], templates: [] })
    .mockResolvedValueOnce({ ...library, mode: "local", members: [] })
    .mockResolvedValueOnce({ ...preview, missing_sources: ["private-mcp"] });
  const close = open();
  await click("fallback");
  await click("new");
  expect(screen.getAllByRole("radio")).toHaveLength(1);
  fireEvent.click(screen.getByText("boards.page.cancel"));
  await click("view");
  expect(await screen.findByText(label("missing"))).toBeVisible();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    "/boards/templates?local=false",
    "/boards/templates?local=true",
    "/boards/templates/tpl/copy?local=true&revision=2",
  ]);
  expect(localStorage.getItem(key)).toBeNull();
  await click("subscribe");
  const state = read();
  const installed = state.boards.find((b) => b.id === state.activeId)!;
  expect(installed.subscription).toEqual({
    mode: "local",
    id: "tpl",
    revision: 2,
  });
  expect(installed.cards[0].recipe).toBe("my-query");
  expect(close).toHaveBeenCalledOnce();
});

it("shows inaccessible data sources and prevents empty or unauthorized imports", async () => {
  fetch
    .mockResolvedValueOnce({
      ...library,
      templates: [{ ...template, mine: false }],
    })
    .mockResolvedValueOnce({
      ...preview,
      cards: [],
      missing_sources: ["denied"],
    });
  open();
  await click("view");
  expect(await screen.findByText(label("noAccess"))).toBeVisible();
  expect(screen.queryByText(label("copy"))).toBeNull();
  expect(screen.queryByText(label("subscribe"))).toBeNull();
  await click("back");
  expect(screen.queryByText(label("revoke"))).toBeNull();
  expect(screen.queryByText(label("update"))).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
});

it("syncs on confirmation and preserves personal changes on the previous board", async () => {
  const old = {
    ...board,
    name: "Shared",
    subscription: { mode: "enterprise", id: "tpl", revision: 1 },
  };
  localStorage.setItem(
    key,
    JSON.stringify({ boards: [old], activeId: old.id }),
  );
  fetch.mockResolvedValueOnce(library).mockResolvedValueOnce(preview);
  open();
  await click("viewUpdate");
  expect(await screen.findByText(label("syncHint"))).toBeVisible();
  expect(read().boards).toEqual([old]);
  await click("sync");
  const [previous, next] = read().boards;
  expect(previous.subscription).toBeUndefined();
  expect(previous.cards).toEqual(old.cards);
  expect(next.name).toBe("Shared (2)");
  expect(next.subscription).toEqual({
    mode: "enterprise",
    id: "tpl",
    revision: 2,
  });
  expect(next.page).toBeUndefined();
});

it("does not mix local and enterprise subscriptions or persist unrecognized fields", () => {
  const old: Board = {
    ...board,
    subscription: { mode: "local", id: "tpl", revision: 1 },
  };
  const state = { boards: [old], activeId: old.id };
  const card = {
    ...preview.cards[0],
    id: "original",
    rows: [["private"]],
    alert: { threshold: 1 },
    smart: { prompt: "unsafe" },
  };
  const next = installTemplate(
    state,
    "enterprise",
    { ...preview, cards: [card] },
    true,
  )!;
  expect(next.boards[0]).toEqual(old);
  expect(next.boards[1].cards).toEqual([
    { ...preview.cards[0], id: expect.any(String) },
  ]);
  expect(next.boards[1].cards[0].id).not.toBe("original");
  expect(
    installTemplate(state, "local", preview, false)?.boards[1].subscription,
  ).toBeUndefined();
  expect(
    installTemplate(state, "local", { ...preview, refreshMinutes: -1 }, true),
  ).toBeNull();
});
