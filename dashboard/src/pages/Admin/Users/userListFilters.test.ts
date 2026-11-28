import { expect, it } from "vitest";
import { filterUsers } from "./userListFilters";
const rows = [
  {
    username: "Alice",
    display_name: "甲",
    email: "a@example.invalid",
    role: "admin",
    role_name: "Manager",
    disabled: false,
  },
  {
    username: "Bob",
    role: "analyst",
    role_name: "Data",
    disabled: false,
    login_locked: true,
  },
  {
    username: "Cathy",
    role: "analyst",
    role_name: "Data",
    disabled: true,
    login_locked: true,
  },
];
it("combines search, role and status without treating disabled accounts as locked", () => {
  expect(
    filterUsers(rows, " data ", "analyst", "enabled").map(
      (row) => row.username,
    ),
  ).toEqual(["Bob"]);
  expect(
    filterUsers(rows, "", undefined, "locked").map((row) => row.username),
  ).toEqual(["Bob"]);
  expect(
    filterUsers(rows, "", "analyst", "disabled").map((row) => row.username),
  ).toEqual(["Cathy"]);
});
it("searches names and email case-insensitively and restores all rows when cleared", () => {
  expect(filterUsers(rows, "A@EXAMPLE.INVALID")).toEqual([rows[0]]);
  expect(filterUsers(rows, "甲")).toEqual([rows[0]]);
  expect(filterUsers(rows, "")).toEqual(rows);
  expect(filterUsers(rows, "not-found")).toEqual([]);
});
