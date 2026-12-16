import { describe, expect, it } from "vitest";
import {
  boardTarget,
  canEditBoards,
  isBoardEdit,
  wantsBoardMonitor,
  wantsCodePage,
} from "./boardEdit";

const state = {
  activeId: "a",
  boards: ["经营概览", "销售周报", "生产晨会"].map((name, index) => ({
    id: ["a", "b", "c"][index],
    name,
    cards: [],
    refreshMinutes: 15,
  })),
};

describe("board editor in a direct chat", () => {
  it("follows the account's own primary expert binding", () => {
    const primary = { agent_id: "local", is_team_primary: true };
    expect(canEditBoards(primary)).toBe(true);
    expect(canEditBoards({ ...primary, kind: "team" })).toBe(false);
    expect(canEditBoards({ ...primary, is_team_primary: false })).toBe(false);
    expect(canEditBoards({ ...primary, is_shared: true })).toBe(false);
    expect(canEditBoards({ ...primary, is_owner: false })).toBe(false);
    expect(canEditBoards({ ...primary, bridge: true })).toBe(false);
  });
  it.each([
    ["小通，把我的工作台的第一张卡换成表格", "a"],
    ["帮我把工作台第一张图改成表格", "a"],
    ["把工作台第一张图改成表格，不要改其他", "a"],
    ["把当前看板里的销售周报移到第一行", "a"],
    ["帮我调整「销售周报」看板的布局", "b"],
    ["帮我把工作台自动排版一下", "a"],
    ["修改生产晨会工作台，数据只看最近七天", "c"],
    ["Move the first card of my dashboard to the bottom", "a"],
    ["把外地看板的柱状图改成表格", undefined],
    ["修改销售周报和生产晨会两个看板", undefined],
  ])(
    "routes an explicit request and resolves only unique references: %s",
    (text, id) => {
      expect(isBoardEdit(text)).toBe(true);
      expect(boardTarget(text, state)).toBe(id);
    },
  );
  it.each([
    "我要了解一下我的工作台",
    "工作台布局",
    "怎么修改工作台的刷新时间",
    "教我如何给工作台调整布局",
    "修改工作台需要权限吗",
    "不要修改我的工作台",
    "查询生产看板里昨天的维修量",
    "把这个数据换成表格",
    "@售后 请帮我修改工作台",
    "/skill 修改工作台",
    "帮我写一个调整工作台布局的脚本",
    "帮我新建一个工作台",
    "How do I change my dashboard layout?",
  ])("leaves other input in ordinary chat: %s", (text) => {
    expect(isBoardEdit(text)).toBe(false);
  });
});

describe("personal metric and alert instructions", () => {
  it.each([
    ["负利润订单量超过1000单就提醒我", "a"],
    ["小通，给我的工作台设置一个负利润订单量预警", "a"],
    ["给工作台第一张卡加个预警", "a"],
    ["给负利润订单量设预警", "a"],
    ["把积压量的预警阈值调到 100 台", "a"],
    ["把销售周报的预警关掉", "b"],
    ["帮我设置一个新指标，维修完成量除以总销量", "a"],
    ["帮我把通过率指标目标值调整到 95%", "a"],
    ["在销售周报里新增指标达成率，公式为销量除以目标", "b"],
    ["给「销售周报」看板设置预警，连续两次不达标时通知我", "b"],
    ["暂停生产晨会看板的积压预警", "c"],
    ["给未知看板设置预警", undefined],
    ["恢复销售周报和生产晨会的预警", undefined],
    ["内部时效超过2小时提醒我", "a"],
    ["Notify me if the defect rate exceeds 2%", "a"],
    ["Change my dashboard alert threshold to 500", "a"],
    ["Create a low stock alert on my dashboard", "a"],
  ])("routes %s to the selected monitor editor", (text, id) => {
    expect(wantsBoardMonitor(text)).toBe(true);
    expect(isBoardEdit(text)).toBe(true);
    expect(boardTarget(text, state)).toBe(id);
  });
  it.each([
    "明早8点提醒我查一下库存",
    "超过10分钟提醒我喝水",
    "定个闹钟，每天早上提醒我修改指标",
    "新建一个销售指标看板",
    "帮我创建一个包含预警记录的工作台",
    "工作台的指标怎么设置？",
    "为什么没有收到预警",
    "帮我查一下超过1000单会提醒我的规则",
    "这个月负利润订单量超过1000单了吗",
    "不要设置预警",
    "@售后 负利润订单量超过1000就通知我",
    "/task 设置负利润预警",
    "Set an alarm for 8am",
    "How do I create an alert?",
  ])("keeps questions and ordinary reminders in chat: %s", (text) => {
    expect(isBoardEdit(text)).toBe(false);
  });
  it.each([
    "把工作台第一张指标卡改为柱状图",
    "调整看板的预警卡片布局",
    "把工作台第一张图改成表格",
    "给工作台生成一个代码组件，展示预警数据",
  ])("preserves existing layout and code routes: %s", (text) => {
    expect(wantsBoardMonitor(text)).toBe(false);
    expect(isBoardEdit(text)).toBe(true);
  });
  it("resolves short requests in the workspace without hijacking unrelated chat", () => {
    expect(wantsBoardMonitor("目标改为95%")).toBe(false);
    expect(wantsBoardMonitor("目标改为95%", true)).toBe(true);
    expect(wantsBoardMonitor("把检查周期改成10分钟", true)).toBe(true);
  });
});

it("recognizes code widget creation without taking over general programming questions", () => {
  expect(isBoardEdit("帮我用代码写一个工作台组件，展示各基地的积压量")).toBe(
    true,
  );
  expect(isBoardEdit("给工作台生成一个 JS 组件")).toBe(true);
  expect(isBoardEdit("为工作台用代码生成一个自定义组件，无需解释。")).toBe(
    true,
  );
  expect(isBoardEdit("工作台的代码组件怎么写？")).toBe(false);
  expect(isBoardEdit("帮我写一个代码检查组件")).toBe(false);
});

it.each([
  "我希望小通可以直接写代码生成整个工作台，不局限于单个组件。",
  "用 JavaScript 设计生产看板",
  "给我生成整页仪表板工作台",
  "Write code for a complete dashboard with widgets",
])("routes whole pages before a widget: %s", (prompt) => {
  expect(wantsCodePage(prompt)).toBe(true);
  expect(isBoardEdit(prompt)).toBe(true);
});
it.each([
  "工作台代码怎么写？",
  "请解释整个工作台的代码",
  "为当前工作台用代码生成一个组件",
  "给工作台写一个 JS 组件",
  "不要生成整个工作台的代码",
  "帮我做个工作台",
])("does not redirect to the page generator: %s", (text) => {
  expect(wantsCodePage(text)).toBe(false);
});
