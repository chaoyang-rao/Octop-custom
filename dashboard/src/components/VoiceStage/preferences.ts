export type Preferences = {
  voice: number;
  engine: "business" | "general" | "legacy";
  terms: string;
};
const key = (owner: number) => "octop.voice.v2." + owner;
export function preferences(owner?: number): Preferences {
  const defaults: Preferences = { voice: 0, engine: "business", terms: "" };
  if (!owner) return defaults;
  try {
    const p = JSON.parse(localStorage.getItem(key(owner)) || "{}");
    return {
      // Preserve vocabulary from earlier installs but never restore retired local voices.
      voice: 0,
      engine:
        p.engine === "general" || p.engine === "legacy" ? p.engine : "business",
      terms: typeof p.terms === "string" ? p.terms.slice(0, 2000) : "",
    };
  } catch {
    return defaults;
  }
}
export function savePreferences(owner: number, settings: Preferences) {
  if (owner)
    localStorage.setItem(key(owner), JSON.stringify({ ...settings, voice: 0 }));
}
export const domainTerms =
  "小通 哆啦 爱回收 拍机堂 转转 东莞仓 核价 负利润 品类运营 售后质量 质退率 质退 质检 质检模板 不准入 准入率 配件看板 比货 留货 观品 词元 数巢 漏液 后摄 洗斑 彩点 成色 整机 返修 维修 供应商 绩效核算 申诉 工单 库存 飞书 会议纪要 智能工厂 知识库 工具调用 订单量 通过率 MCP SKU UQC SPMS SOP".split(
    " ",
  );
const safeWord = /^[\p{Script=Han}A-Za-z][\p{Script=Han}A-Za-z -]{1,39}$/u;
export function parseTerms(raw: string) {
  const words = new Set<string>();
  const fixes = new Map<string, string>();
  for (const entry of raw
    .split(/[\n，,、；;]/)
    .map((v) => v.trim())
    .filter(Boolean)) {
    const pair = entry.split(/[=＝]/).map((v) => v.trim());
    const word = pair.at(-1)!;
    if (pair.length > 2 || !safeWord.test(word)) return null;
    if (pair.length === 2) {
      const wrong = pair[0];
      if (
        !safeWord.test(wrong) ||
        wrong === word ||
        /[一二三四五六七八九十零百千万亿]/.test(wrong + word) ||
        fixes.has(wrong)
      )
        return null;
      fixes.set(wrong, word);
    }
    words.add(word);
    if (words.size > 60 || fixes.size > 60) return null;
  }
  return { words: [...words], fixes };
}
const topicHints: [RegExp, string][] = [
  [
    /负利润|negative.?profit/i,
    "负利润情况 负利润单量 负利润金额 负利润占比 负利润订单 负利润明细 销售毛利 单均亏损 亏损原因",
  ],
  [
    /售后|质检|质量|不准入/,
    "质退率 质退量 售后质量 质检差异 不准入率 申诉时效 责任归属",
  ],
  [
    /配件|供应商|库存/,
    "配件库存 维修出库 呆滞物料 库存周转 采购时效 供应商绩效",
  ],
];
export function speechProfile(
  p: Preferences,
  expert: string,
  connectors: string[] = [],
) {
  const hints = new Set(["你好小通", "小通"]);
  const parsed = parseTerms(p.terms);
  if (p.engine === "business") {
    for (const term of parsed?.words ?? []) hints.add(term);
    const topic = [expert, ...connectors.slice(0, 8)].join(" ").slice(0, 500);
    for (const [pattern, terms] of topicHints)
      if (pattern.test(topic))
        for (const term of terms.split(" ")) hints.add(term);
    for (const term of topic
      .match(/[\p{Script=Han}A-Za-z]{2,32}/gu)
      ?.slice(0, 12) ?? []) {
      hints.add(term);
      const short = term.replace(/专家$|助手$|mcp$/i, "");
      if (short.length >= 2) hints.add(short);
    }
    for (const word of domainTerms) hints.add(word);
  }
  const fixes = p.engine === "business" ? parsed?.fixes : null;
  const ordered = [...(fixes?.keys() ?? [])].sort(
    (a, b) => b.length - a.length,
  );
  function correct(raw: string) {
    // English terms are often emitted one letter at a time. Preserve all numbers.
    if (p.engine !== "business") return raw;
    let text = raw
      .replace(/(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])/g, "")
      .replace(
        /\b(?:M\s*C\s*P|S\s*K\s*U|U\s*Q\s*C|S\s*P\s*M\s*S|S\s*O\s*P)\b/gi,
        (m) => m.replace(/\s/g, "").toUpperCase(),
      );
    // Only normalize the unmistakable homophones in a profit-specific scope.
    // "福利院" and "负利率" have legitimate unrelated meanings; never rewrite them here.
    if (
      hints.has("负利润情况") &&
      !fixes?.has("附利润") &&
      !fixes?.has("副利润")
    ) {
      text = text.replace(/(?:附|副)利润/g, "负利润");
    }
    // Apply the member's explicit replacements once, without chaining them.
    if (ordered.length && fixes) {
      const pattern = ordered
        .map((k) => (/^[A-Za-z -]+$/.test(k) ? "\\b" + k + "\\b" : k))
        .join("|");
      text = text.replace(new RegExp(pattern, "gu"), (k) => fixes.get(k) ?? k);
    }
    return text;
  }
  return { words: [...hints].join("\n"), correct, engine: p.engine };
}
