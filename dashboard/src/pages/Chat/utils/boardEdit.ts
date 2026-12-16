import type { BoardState } from "../../Boards/types";
import type { OctopAgent } from "../../../context/AgentContext";
import { isRemoteShadowAgent } from "../../../utils/remoteExpert";
import { isTeamAgent } from "../../../utils/teamAgent";

export function canEditBoards(
  agent: Pick<
    OctopAgent,
    | "agent_id"
    | "bridge"
    | "kind"
    | "is_team_primary"
    | "is_owner"
    | "is_shared"
  > | null,
) {
  return Boolean(
    agent?.is_team_primary &&
      !isTeamAgent(agent) &&
      !isRemoteShadowAgent(agent) &&
      !agent.is_shared &&
      agent.is_owner !== false,
  );
}

// Whole-page requests take precedence when the prompt also describes inner widgets.
export function wantsCodePage(text: string) {
  if (
    !/工作台|看板|大屏|dashboard|workbench/i.test(text) ||
    !/做|写|设计|编写|生成|创建|开发|搭建|实现|重写|改写|build|create|design|generate|write/i.test(
      text,
    ) ||
    /^\/|^@|怎么|如何|教程|为什么|^(请)?(解释|不要|别写)|\b(?:how|why|don't)\b/i.test(
      text.trim(),
    )
  )
    return false;
  const whole =
    /整[个张页套]|全[页面屏]|完整的?(?:工作台|看板|大屏)|一整|整版|whole|full[ -]?page|entire|complete (?:workbench|dashboard)/i.test(
      text,
    );
  const coding = /代码|javascript|\bjs\b|\bcode\b/i.test(text);
  if (!whole && /组件|小部件|widget/i.test(text)) return false;
  return (
    (coding || /整页|整版|full[ -]?page/i.test(text)) &&
    !/说明|开发文档|报错|代码审查|代码检查/.test(text.split(/[，。；,]/, 1)[0])
  );
}

// An explicit creation request opens the code studio with a draft. No source is run on navigation.
export function wantsCodeWidget(text: string) {
  return (
    /工作台|看板|dashboard|board/i.test(text) &&
    /组件|小部件|widget/i.test(text) &&
    /代码|javascript|js\b|code/i.test(text) &&
    /做|写|生成|创建|添加|开发|build|create|generate|write/i.test(text) &&
    !/^\/|[@?？吗]|怎么|如何|为什么|教程|^(请)?(解释|不要|别写)|\b(?:how|why|don't)\b/i.test(
      text.trim(),
    )
  );
}

// Route requests only. The monitor planner resolves fields, units and thresholds.
export function wantsBoardMonitor(text: string, inBoard = false) {
  const prompt = text.trim().normalize("NFKC");
  if (
    !prompt ||
    /^\/|[@?吗]|怎么|如何|为什么|什么|是否|哪些|多少|教程|解释|方案|代码|脚本|已设置|设置过|不要设置|别设置|^(?:请)?(?:不要|别)|\b(?:how|why|explain|don't)\b/i.test(
      prompt,
    ) ||
    /^(?:小通[, ]*)?(?:请|帮我|请帮我)?(?:查[询看下]|查一下|看看|列出|分析|统计)|^(?:show|list|find)\b/i.test(
      prompt,
    ) ||
    /闹钟|提醒我(?:明天|每天|去|查看|检查|设置|修改|看)|\bremind me (?:to|at|tomorrow)\b/i.test(
      prompt,
    ) ||
    /(?:新建|搭建|创建|生成)[^,。]*(?:看板|工作台)(?:$|[,。]|展示|显示)|\bcreate (?:a |an )?(?:new )?(?:metric |alert )?dashboard\b(?! (?:alert|metric|threshold))/i.test(
      prompt,
    )
  )
    return false;

  const condition =
    /高于|超过|超出|超限|低于|少于|多于|大于|小于|跌破|突破|达到|以上|以下|未达标|超\s*\d|[<>≥≤]|\b(?:above|below|over|under|exceeds?|reaches?)\b/i.test(
      prompt,
    );
  const notify =
    /预警|告警|警报|提醒|通知|推送|告诉我|发消息|\b(?:alert|notify|warn|remind|ping)\b/i.test(
      prompt,
    );
  if (condition && notify) {
    // "超过十分钟提醒我" is a timer, even though it contains a comparison.
    return (
      !/(?:超过|达到|大于|超)\s*[\d一二三四五六七八九十半]+\s*(?:秒|分钟|小时|天)\s*(?:后|就)?提醒/i.test(
        prompt,
      ) ||
      inBoard ||
      /工作台|看板|卡片|时效|时长|耗时|等待/.test(prompt)
    );
  }
  const scoped =
    inBoard ||
    /工作台|看板|卡片|张卡|\b(?:dashboard|board|card)\b/i.test(prompt);
  const rule =
    /预警|告警|警报|阈值|监控规则|目标值|\b(?:alerts?|thresholds?)\b/i.test(
      prompt,
    );
  const metric = /指标(?!卡)|\b(?:metrics?|kpi)\b/i.test(prompt);
  const change =
    /设[置定为成个一]|[加建][个一]|[设加](?:预警|告警|指标)|新[建增]|添加|创建|定义|修改|调整|更改|[改调][为成到下高低]|[上下]调|开启|打开|启用|关闭|关掉|停用|暂停|恢复|取消|\b(?:add|set|create|define|change|update|edit|enable|disable|pause|resume|turn on|turn off)\b/i.test(
      prompt,
    );
  if (
    /布局|排版|改成.*(?:图|表格)|置顶|排序|颜色|卡片标题|\b(?:layout|color)\b/i.test(
      prompt,
    ) ||
    (!rule && /图表|表格|折线|柱状|\b(?:chart|table)\b/i.test(prompt))
  )
    return false;
  if (
    change &&
    (rule ||
      metric ||
      (scoped &&
        /提醒|通知|目标|公式|检查周期|连续次数|\b(?:target|goal|formula)\b/i.test(
          prompt,
        )))
  )
    return true;
  return (
    scoped &&
    ((condition && /监控|阈值/.test(prompt)) ||
      /(?:目标值?|阈值)\s*(?:为|是|设)?\s*\d/.test(prompt))
  );
}

// This is an intent gate only. The shared editor interprets the actual changes.
export function isBoardEdit(text: string) {
  if (wantsCodePage(text) || wantsCodeWidget(text)) return true;
  if (wantsBoardMonitor(text)) return true;
  if (!/工作台|看板|\b(?:dashboard|board)\b/i.test(text)) return false;
  if (
    /^\/|[@?？吗]|怎么|如何|为什么|什么|是否|能否|教程|方案|代码|脚本|修改[了的]|\b(?:how|why|can i)\b/i.test(
      text,
    )
  )
    return false;
  const request = text.split(/不要|别改|\bdon't\b/i, 1)[0];
  return /修改|调整|[改调换][为成下大小]|[改换]一下|更改|设为|设置成|重排|重新布局|排版|自动布局|整理布局|移[除动]|[调移放挪][到至在]|置顶|放大|缩小|删[除掉]|只看|筛选[为出]|\b(?:edit|change|move|reorder|replace|resize|remove|switch|set|auto[- ]?layout)\b/i.test(
    request,
  );
}

export function boardTarget(prompt: string, { boards, activeId }: BoardState) {
  if (!prompt) return;
  const normalize = (text: string) => text.replace(/\s+/g, "").toLowerCase();
  const plain = normalize(prompt);
  const [before, after, extra] = plain.split(/工作台|看板|dashboard|board/);
  // An explicitly named card in the current board must not redirect to a
  // different board with that same name.
  if (
    extra === undefined &&
    after !== undefined &&
    (!before ||
      /(?:我的|当前的?|这个|该|把|将|给|在|到|修改|调整|编辑|my|this|the|current)$/.test(
        before,
      )) &&
    (!after ||
      /^(?:[的里中内上，,第]|改|把|调整|重新|自动|整理|排|移|换|放|只看|to|and)/.test(
        after,
      ) ||
      (wantsBoardMonitor(prompt) &&
        /^(?:设置|设定|新增|创建|添加|开启|暂停|预警|指标|阈值|alert|metric|threshold)/.test(
          after,
        )))
  ) {
    return activeId;
  }
  const matches = boards.filter(
    ({ name }) => name.trim() && plain.includes(normalize(name)),
  );
  if (!matches.length && after === undefined && wantsBoardMonitor(prompt))
    return activeId;
  return matches.length === 1 ? matches[0].id : undefined;
}
