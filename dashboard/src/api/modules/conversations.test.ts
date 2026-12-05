import { expect, it, vi } from "vitest";
import { request } from "../request";
import { conversationsApi } from "./conversations";

vi.mock("../request", () => ({ request: vi.fn() }));

it("omits an unset expert filter and preserves false and zero parameters", () => {
  conversationsApi.list({ agent_id: undefined, archived: false, offset: 0 });
  expect(request).toHaveBeenCalledWith(
    "/conversations?archived=false&offset=0",
  );
});
