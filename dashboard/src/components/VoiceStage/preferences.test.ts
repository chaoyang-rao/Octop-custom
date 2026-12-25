import { afterEach, expect, it } from "vitest";
import {
  parseTerms,
  preferences,
  savePreferences,
  speechProfile,
} from "./preferences";
afterEach(() => localStorage.clear());
it("retires previous speaker selections while preserving owner-specific business terms", () => {
  const legacy = {
    voice: 50,
    engine: "business",
    terms: "北坡配件\n质推率=质退率",
  } as const;
  localStorage.setItem("octop.voice.v2.7", JSON.stringify(legacy));
  expect(preferences(7)).toEqual({ ...legacy, voice: 0 });
  expect(preferences(8)).toEqual({ voice: 0, engine: "business", terms: "" });
  savePreferences(7, legacy);
  expect(JSON.parse(localStorage.getItem("octop.voice.v2.7")!)).toEqual({
    ...legacy,
    voice: 0,
  });
});
it("boosts business terms and current expert, and only replaces explicit pairs", () => {
  const profile = speechProfile(
    {
      voice: 0,
      engine: "business",
      terms: "北坡配件\n质推率=质退率\n仓库=站点\n站点=大区",
    },
    "售后质量专家",
  );
  const terms = profile.words.split("\n");
  expect(terms).toEqual(
    expect.arrayContaining([
      "你好小通",
      "负利润",
      "不准入",
      "售后质量",
      "北坡配件",
      "质退率",
    ]),
  );
  expect(new Set(terms).size).toEqual(terms.length);
  expect(profile.correct("核 对 质 推 率 3.75% 和 S K U 10025")).toBe(
    "核对质退率 3.75% 和 SKU 10025",
  );
  expect(profile.correct("仓库")).toBe("站点");
  expect(profile.correct("负利闰 12.5%")).toBe("负利闰 12.5%");
});
it.each(["general", "legacy"] as const)(
  "keeps %s free of business corrections",
  (engine) => {
    const profile = speechProfile(
      { voice: 0, engine, terms: "副利润=负利润" },
      "售后专家",
    );
    expect(profile.words).not.toContain("负利润");
    expect(profile.correct("副利润 3")).toEqual("副利润 3");
  },
);
it.each([
  "成本=123",
  "金额=一千",
  "质退率:90",
  "A.*=订单",
  "质推率=质退率\n质推率=别的词",
])("rejects unsupported edits %s", (s) => {
  expect(parseTerms(s)).toBeNull();
});

it("limits profit-specific terms and homophones to that expert or explicitly selected source", () => {
  const setting = preferences(5);
  const business = speechProfile(setting, "小通", ["负利润mcp"]);
  expect(business.words.split("\n")).toContain("负利润情况");
  expect(business.correct("查 附 利 润")).toBe("查负利润");
  expect(business.correct("福利院和负利率")).toBe("福利院和负利率");
  expect(speechProfile(setting, "小通").correct("附利润")).toBe("附利润");
  expect(
    speechProfile({ ...setting, engine: "general" }, "负利润专家").correct(
      "附利润",
    ),
  ).toBe("附利润");
});
