import {
  lazy,
  Suspense,
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  Alert,
  App,
  Badge,
  Button,
  Dropdown,
  Empty,
  Input,
  type InputRef,
  Modal,
  Select,
  Space,
  Tooltip,
} from "antd";
import {
  BellRing,
  UsersRound,
  ArrowLeft,
  ArrowRight,
  Check,
  ChevronDown,
  CirclePlus,
  CodeXml,
  Copy,
  Undo2,
  Ellipsis,
  GripVertical,
  LayoutGrid,
  Maximize2,
  Pencil,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings2,
  SlidersHorizontal,
  Trash2,
} from "lucide-react";
import {
  ActionIcon,
  AnalysisIcon,
  AutoLayoutIcon,
  BarIcon,
  KpiIcon,
  LineIcon,
  NoteIcon,
  PromptIcon,
  TableIcon,
  WidgetIcon,
} from "./boardIcons";
import { fetchBoardMetrics, refreshBoardCard } from "../../api/modules/boards";
import { parseApiError } from "../../utils/apiError";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { useIsMobile } from "../../hooks/useIsMobile";
import PageShell from "../../layouts/PageShell";
import MonitorConversation from "./MonitorConversation";
import MonitorCenter, { MonitorStatus } from "./MonitorCenter";
import { useBoardMonitors, matchesSource } from "./useBoardMonitors";
import Collaboration from "./Collaboration";
import BoardData, { cardTitle } from "./BoardData";
import SavedPage from "./SavedPage";
import { makePage, type PageDraft } from "./pageModel";
import BoardPrompt from "./BoardPrompt";
import BoardEditDialog from "./BoardEditDialog";
import CardEditor from "./CardEditor";
import BoardFilters from "./BoardFilters";
import { useBoardFilters } from "./useBoardFilters";
import { boardTables } from "./smartData";
import AskData from "./AskData";
import SmartCard from "./SmartCard";
import SmartEditor from "./SmartEditor";
import { cloneBoard, newId, useBoards } from "./model";
import {
  autoLayoutCards,
  computeResizedSize,
  resolveVisualSpans,
  sameCardLayout,
  type LayoutPreset,
  type ResizeAxis,
} from "./boardLayout";
import {
  boardThemes,
  metricSources,
  refreshOptions,
  type Board,
  type BoardCard,
  type BoardPoint,
  type BoardTheme,
  type DynamicCard,
  type SourceData,
  type SourceId,
} from "./types";
import styles from "./index.module.less";

const labels = "boards.page.";
const BoardPageStudio = lazy(() => import("./BoardPageStudio"));

function useBoardData(board: Board, planning: boolean, inStudio: boolean) {
  // A source is fetched once per board refresh, even when multiple cards need it.
  const sources = [
    ...new Set(
      board.cards.flatMap((card) =>
        card.metrics.map((id) => metricSources[id]),
      ),
    ),
  ].sort();
  const key = sources.join(",");
  const recipes = [
    ...new Set(
      board.cards.flatMap((card) => (card.recipe ? [card.recipe] : [])),
    ),
  ].sort();
  const recipesKey = JSON.stringify(recipes);
  const active = !!key || !!recipes.length;
  const [dynamic, setDynamic] = useState<Map<string, DynamicCard | string>>(
    new Map(),
  );
  // Expanding one recipe shouldn't repeat successful sibling reads.
  const expanded = useRef<Map<string, DynamicCard | string>>();
  const [rows, setRows] = useState<
    Partial<Record<SourceId, SourceData | null>>
  >({});
  const [revision, refresh] = useState(0);
  const [visible, setVisible] = useState(!document.hidden);
  const cardControllers = useRef(new Map<string, AbortController>());
  function abortCardRefreshes() {
    for (const ctrl of cardControllers.current.values()) ctrl.abort();
    cardControllers.current.clear();
  }
  useEffect(() => abortCardRefreshes, [board.id, revision, visible]);
  useEffect(() => {
    function visibility() {
      // Hide stale values immediately, but let a user-requested preview finish first.
      if (document.hidden || !planning) setVisible(!document.hidden);
    }
    visibility();
    document.addEventListener("visibilitychange", visibility);
    return () => document.removeEventListener("visibilitychange", visibility);
  }, [planning]);
  useEffect(() => {
    const minutes = board.refreshMinutes;
    if (
      planning ||
      inStudio ||
      !visible ||
      !minutes ||
      !refreshOptions.includes(minutes) ||
      !active
    )
      return;
    const timer = window.setInterval(
      () => refresh((n) => n + 1),
      minutes * 60_000,
    );
    return () => window.clearInterval(timer);
  }, [planning, inStudio, visible, board.refreshMinutes, active, board.id]);
  useEffect(() => {
    setRows({});
    if (!key || !visible) return;
    const controller = new AbortController();
    for (const source of key.split(",") as SourceId[]) {
      void fetchBoardMetrics([source], controller.signal)
        .then((data) => data.find((row) => row.source === source) ?? null)
        .catch(() => null)
        .then((data) => {
          if (!controller.signal.aborted)
            setRows((previous) => ({ ...previous, [source]: data }));
        });
    }
    return () => controller.abort();
  }, [key, board.id, revision, visible]);
  useEffect(() => {
    const all = JSON.parse(recipesKey) as string[];
    const keep = visible && expanded.current;
    expanded.current = undefined;
    const initial = new Map<string, DynamicCard | string>();
    if (keep) {
      for (const recipe of all) {
        const item = keep.get(recipe);
        if (item !== undefined) initial.set(recipe, item);
      }
    }
    setDynamic(initial);
    if (!visible) return;
    const controller = new AbortController();
    const queue = all.filter((recipe) => !initial.has(recipe)).values();
    async function worker() {
      for (const recipe of queue) {
        if (controller.signal.aborted) return;
        const result = await refreshBoardCard(recipe, controller.signal).catch(
          (e: unknown) => parseApiError(e)?.message ?? "",
        );
        if (controller.signal.aborted) return;
        setDynamic((previous) => new Map(previous).set(recipe, result));
      }
    }
    // Workers drain the whole queue, including cards past the first batch.
    for (let n = 0; n < Math.min(3, all.length); n++) void worker();
    return () => controller.abort();
  }, [recipesKey, board.id, revision, visible]);
  return {
    active,
    dynamic,
    keepExpanded: (next: DynamicCard) => {
      expanded.current = new Map(dynamic).set(next.recipe, next);
    },
    pendingRecipe: recipes.some((recipe) => !dynamic.has(recipe)),
    pending: sources.filter((id) => rows[id] === undefined),
    error: sources.some((id) => rows[id] === null),
    data: Object.values(rows).filter((row): row is SourceData => !!row),
    refresh: () => refresh((n) => n + 1),
    refreshCard: (card: BoardCard) => {
      if (!visible) return;
      const targets =
        card.type === "widget" && !card.recipe && card.smart?.sourceIds.length
          ? board.cards.filter((c) => card.smart?.sourceIds.includes(c.id))
          : [card];
      const targetRecipes = [
        ...new Set(targets.flatMap((c) => (c.recipe ? [c.recipe] : []))),
      ];
      const targetSources = [
        ...new Set(
          targets.flatMap((c) => c.metrics.map((id) => metricSources[id])),
        ),
      ];
      for (const recipe of targetRecipes) {
        const slot = "recipe:" + recipe;
        cardControllers.current.get(slot)?.abort();
        const controller = new AbortController();
        cardControllers.current.set(slot, controller);
        setDynamic((previous) => {
          const next = new Map(previous);
          next.delete(recipe);
          return next;
        });
        void refreshBoardCard(recipe, controller.signal)
          .catch((e: unknown) => parseApiError(e)?.message ?? "")
          .then((result) => {
            if (controller.signal.aborted) return;
            if (cardControllers.current.get(slot) === controller)
              cardControllers.current.delete(slot);
            setDynamic((previous) => new Map(previous).set(recipe, result));
          });
      }
      for (const source of targetSources) {
        const slot = "source:" + source;
        cardControllers.current.get(slot)?.abort();
        const controller = new AbortController();
        cardControllers.current.set(slot, controller);
        setRows((previous) => {
          const next = { ...previous };
          delete next[source];
          return next;
        });
        void fetchBoardMetrics([source], controller.signal)
          .then((list) => list.find((row) => row.source === source) ?? null)
          .catch(() => null)
          .then((result) => {
            if (controller.signal.aborted) return;
            if (cardControllers.current.get(slot) === controller)
              cardControllers.current.delete(slot);
            setRows((previous) => ({ ...previous, [source]: result }));
          });
      }
    },
  };
}

const smartIcons = {
  analysis: AnalysisIcon,
  action: ActionIcon,
  widget: WidgetIcon,
};
type SmartKind = keyof typeof smartIcons;

const cardIcons: Record<BoardCard["type"], typeof KpiIcon> = {
  kpi: KpiIcon,
  bar: BarIcon,
  line: LineIcon,
  table: TableIcon,
  note: NoteIcon,
  analysis: AnalysisIcon,
  action: ActionIcon,
  widget: WidgetIcon,
};
const layoutPresets: LayoutPreset[] = ["smart", "compact", "focus"];

function cardSlot(id: string): number {
  let sum = 0;
  for (let i = 0; i < id.length; i++) sum += id.charCodeAt(i);
  return sum % 3;
}

function canRefreshCard(card: BoardCard): boolean {
  return Boolean(
    card.recipe ||
      card.metrics.length ||
      (card.type === "widget" && card.smart?.sourceIds.length),
  );
}

const promptHiddenKey = "octop:boards:prompt-hidden";
function readPromptHidden(): boolean {
  try {
    return sessionStorage.getItem(promptHiddenKey) === "1";
  } catch {
    return false;
  }
}
function writePromptHidden(hidden: boolean) {
  try {
    if (hidden) sessionStorage.setItem(promptHiddenKey, "1");
    else sessionStorage.removeItem(promptHiddenKey);
  } catch {
    /* Ignore restricted storage environments. */
  }
}

function Workspace() {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const mobile = useIsMobile();
  const timeZone = useServerTimezone();
  const [state, save] = useBoards();
  const board =
    state.boards.find((item) => item.id === state.activeId) ?? state.boards[0];
  const { cards } = board;
  const monitoring = useBoardMonitors();
  const [monitorDialog, setMonitorDialog] = useState<{
    initialCardId?: string;
  }>();
  const [monitorChat, setMonitorChat] = useState<{
    board: Board;
    initialCardId?: string;
    initialMonitorId?: string;
    initialPrompt?: string;
  }>();
  const [noticeView, setNoticeView] = useState<string>();
  const [sharing, setSharing] = useState<{ initialCardId?: string }>();
  function openMetrics(initialCardId?: string) {
    setMonitorDialog({ initialCardId });
    void monitoring.reload();
  }
  const [pageStudio, setPageStudio] = useState<{
    base: Board;
    editing: boolean;
    prompt?: string;
  }>();
  const [undoPage, setUndoPage] = useState<{
    previous: Board;
    applied: Board;
  }>();
  const [studio, setStudio] = useState<{
    kind: SmartKind;
    card?: BoardCard;
    initialCardId?: string;
    initialPrompt?: string;
    initialCodeMode?: boolean;
  }>();
  const [point, setPoint] = useState<BoardPoint & { cardId: string }>();
  const [expandedCardId, setExpandedCardId] = useState<string>();
  const [promptHidden, setPromptHidden] = useState(readPromptHidden);
  function togglePrompt(hidden: boolean) {
    setPromptHidden(hidden);
    writePromptHidden(hidden);
  }
  useEffect(() => {
    const hide = () => {
      if (document.hidden) setPoint(undefined);
    };
    document.addEventListener("visibilitychange", hide);
    return () => document.removeEventListener("visibilitychange", hide);
  }, []);
  const sections = useRef(new Map<string, HTMLElement>());
  const gridRef = useRef<HTMLDivElement>(null);
  const [resize, setResize] = useState<{
    id: string;
    width: BoardCard["width"];
    height?: number;
  }>();
  const resizeCleanup = useRef<() => void>();
  useEffect(() => () => resizeCleanup.current?.(), []);
  function jump(id: string) {
    const el = sections.current.get(id);
    el?.scrollIntoView({
      block: "center",
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches
        ? "auto"
        : "smooth",
    });
    el?.focus({ preventScroll: true });
  }
  useEffect(() => {
    setPoint(undefined);
    setStudio(undefined);
    setExpandedCardId(undefined);
  }, [board.id]);
  const location = useLocation();
  const navigate = useNavigate();
  function openPage(prompt?: string, editing = false) {
    setPageStudio({ base: board, editing: editing && !!board.page, prompt });
  }
  function openCode(initialPrompt: string) {
    setStudio({ kind: "widget", initialCodeMode: true, initialPrompt });
  }
  useEffect(() => {
    if (
      typeof location.state?.boardPrompt === "string" &&
      location.state.boardPrompt.trim()
    ) {
      setPromptHidden(false);
      writePromptHidden(false);
      return;
    }
    if (location.state?.monitorEvents) {
      setNoticeView(location.key);
      navigate(location.pathname, { replace: true, state: null });
      return;
    }
    const pageRequest = location.state?.pageRequest;
    if (pageRequest && typeof pageRequest.prompt === "string") {
      const targetId = pageRequest.targetId ?? board.id;
      const target = state.boards.find((item) => item.id === targetId);
      if (
        target &&
        (targetId === board.id || save({ ...state, activeId: targetId }))
      ) {
        setPageStudio({
          base: target,
          editing: !!target.page && pageRequest.editing === true,
          prompt: pageRequest.prompt.slice(0, 2400),
        });
      }
      navigate(location.pathname, { replace: true, state: null });
      return;
    }
    const prompt = location.state?.codeWidgetPrompt;
    if (typeof prompt === "string" && prompt.trim()) {
      if (board.page) message.info(t("boards.studio.onlyOnPage"));
      else openCode(prompt.trim().slice(0, 2400));
      navigate(location.pathname, { replace: true, state: null });
    }
  }, [
    location.state,
    location.key,
    location.pathname,
    navigate,
    board,
    state,
    save,
    message,
    t,
  ]);
  const [planning, setPlanning] = useState(false);
  const [editMode, setEditMode] = useState(false);
  const [conversation, setConversation] = useState<{
    initialCardId?: string;
    initialPrompt?: string;
  }>();
  const {
    active,
    pending,
    pendingRecipe,
    dynamic,
    keepExpanded,
    error,
    data,
    refresh,
    refreshCard,
  } = useBoardData(board, planning || !!conversation || !!point, !!pageStudio);
  const studioData =
    pageStudio || monitorDialog || noticeView
      ? boardTables(cards, data, dynamic, {}, new Set(), {})
      : undefined;
  const filters = useBoardFilters(board, data, dynamic);
  const datasets = boardTables(
    filters.cards,
    filters.data,
    filters.dynamic,
    filters.notes,
    filters.excluded,
    filters.applied,
  );
  function openPoint(card: BoardCard, selection: BoardPoint) {
    const cardId = card.recipe ? card.id : card.smart?.sourceIds[0] ?? card.id;
    if (datasets[cardId]) setPoint({ ...selection, cardId });
  }
  function smartItems(initialCardId?: string) {
    return (Object.keys(smartIcons) as SmartKind[]).map((kind) => {
      const Icon = smartIcons[kind];
      return {
        key: kind,
        label: t("boards.smart." + kind),
        icon: <Icon size={15} />,
        onClick: () => setStudio({ kind, initialCardId }),
      };
    });
  }
  const refreshing = pending.length > 0 || pendingRecipe;
  const promptInput = useRef<InputRef>(null);
  const [naming, setNaming] = useState<"new" | "rename">();
  const [name, setName] = useState("");
  const [editor, setEditor] = useState<"add" | BoardCard>();
  const [editing, setEditing] = useState(false);
  const [undoLayout, setUndoLayout] = useState<{
    boardId: string;
    previous: BoardCard[];
    applied: BoardCard[];
  }>();
  const [over, setOver] = useState<string>();
  const drag = useRef<string>();
  function update(changes: Partial<Board>) {
    return save({
      ...state,
      boards: state.boards.map((item) =>
        item.id === board.id ? { ...board, ...changes } : item,
      ),
    });
  }
  function savePage(draft: PageDraft, asCopy: boolean) {
    if (!pageStudio || !draft.code.trim() || !draft.name.trim()) return false;
    const replace = pageStudio.editing && !asCopy;
    if (
      board.id !== pageStudio.base.id ||
      JSON.stringify(board) !== JSON.stringify(pageStudio.base)
    ) {
      message.warning(t("boards.studio.changed"));
      return false;
    }
    const next = makePage(draft, replace ? board.id : undefined);
    if (replace) {
      if (board.subscription) next.subscription = board.subscription;
      if (duplicate(next.name, board.id)) return false;
    } else {
      let n = 2;
      while (state.boards.some((item) => item.name === next.name)) {
        next.name = draft.name.trim().slice(0, 52) + " (" + n++ + ")";
      }
    }
    const boards = replace
      ? state.boards.map((item) => (item.id === board.id ? next : item))
      : [...state.boards, next];
    if (!save({ activeId: next.id, boards })) return false;
    setUndoPage(replace ? { previous: board, applied: next } : undefined);
    filters.clear();
    setEditing(false);
    setEditMode(false);
    message.success(t("boards.studio.saved"));
    return true;
  }
  function duplicate(name: string, except?: string) {
    if (!state.boards.some((item) => item.name === name && item.id !== except))
      return false;
    message.warning(t("boardChat.duplicate"));
    return true;
  }
  function create(next: Pick<Board, "name" | "cards" | "refreshMinutes">) {
    if (duplicate(next.name)) return false;
    const id = newId();
    const success = save({
      activeId: id,
      boards: [...state.boards, { ...next, id }],
    });
    if (success) setEditing(false);
    return success;
  }
  function submitName() {
    const next = name.trim();
    if (!next || (naming === "rename" && duplicate(next, board.id))) return;
    if (
      naming === "new"
        ? create({ name: next, cards: [], refreshMinutes: 0 })
        : update({ name: next })
    )
      setNaming(undefined);
  }
  function confirmDelete(card?: BoardCard) {
    modal.confirm({
      title: t(labels + "deleteConfirm", {
        name: card ? cardTitle(card, t(labels + card.type)) : board.name,
      }),
      content: (
        <>
          {monitoring.monitors.some(
            (m) =>
              m.enabled &&
              m.boardId === board.id &&
              (!card || card.id === m.cardId),
          ) && <p>{t("boards.monitor.pauseHint")}</p>}
          {card
            ? cards.some(
                (c) =>
                  c.smart?.sourceIds.includes(card.id) ||
                  c.smart?.targetId === card.id,
              )
              ? t("boards.smart.inUse")
              : undefined
            : t(labels + "deleteHint")}
        </>
      ),
      okText: t(labels + (card ? "removeCard" : "remove")),
      cancelText: t(labels + "cancel"),
      okButtonProps: { danger: true },
      onOk: () => {
        if (card) {
          if (expandedCardId === card.id) setExpandedCardId(undefined);
          update({ cards: cards.filter((item) => item.id !== card.id) });
        } else {
          const remaining = state.boards.filter((item) => item.id !== board.id);
          if (
            remaining.length &&
            save({ boards: remaining, activeId: remaining[0].id })
          )
            setEditing(false);
        }
      },
    });
  }
  function move(from: number, to: number) {
    if (from === to || from < 0 || to < 0 || to >= cards.length) return;
    const next = [...cards];
    next.splice(to, 0, next.splice(from, 1)[0]);
    update({ cards: next });
  }
  function stopDrag() {
    drag.current = undefined;
    setOver(undefined);
  }
  function resetCardHeight(cardId: string) {
    if (!cards.some((item) => item.id === cardId && item.height !== undefined))
      return;
    update({
      cards: cards.map((item) => {
        if (item.id !== cardId) return item;
        const copy = { ...item };
        delete copy.height;
        return copy;
      }),
    });
  }
  function startResize(
    event: ReactPointerEvent<HTMLElement>,
    card: BoardCard,
    axis: ResizeAxis,
  ) {
    if (event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    const cardEl = sections.current.get(card.id);
    const gridEl = gridRef.current;
    if (!cardEl || !gridEl) return;
    const cardRect = cardEl.getBoundingClientRect();
    const gridRect = gridEl.getBoundingClientRect();
    const startX = event.clientX;
    const startY = event.clientY;
    const startPxWidth = cardRect.width;
    const startPxHeight = cardRect.height;
    const gridPxWidth = gridRect.width;
    const initialWidth = card.width;
    const initialHeight = card.height;
    let latest: { width: BoardCard["width"]; height?: number } = {
      width: initialWidth,
      height: initialHeight,
    };
    setResize({ id: card.id, ...latest });
    const prevSelect = document.body.style.userSelect;
    document.body.style.userSelect = "none";

    function onMove(moveEvent: PointerEvent) {
      latest = computeResizedSize({
        axis,
        dx: moveEvent.clientX - startX,
        dy: moveEvent.clientY - startY,
        startPxWidth,
        startPxHeight,
        gridPxWidth,
        initialWidth,
        initialHeight,
      });
      setResize({ id: card.id, ...latest });
    }

    function finish(commit: boolean) {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      resizeCleanup.current = undefined;
      document.body.style.userSelect = prevSelect;
      setResize(undefined);
      if (
        commit &&
        (latest.width !== initialWidth || latest.height !== initialHeight)
      ) {
        update({
          cards: cards.map((item) => {
            if (item.id !== card.id) return item;
            const next: BoardCard = { ...item, width: latest.width };
            if (latest.height != null) next.height = latest.height;
            else delete next.height;
            return next;
          }),
        });
      }
    }
    const onUp = () => finish(true);
    const onCancel = () => finish(false);
    resizeCleanup.current?.();
    resizeCleanup.current = () => finish(false);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
  }
  function duplicateCurrentBoard() {
    const copy = cloneBoard(
      board,
      state.boards.map((item) => item.name),
      t(labels + "copySuffix"),
    );
    if (save({ activeId: copy.id, boards: [...state.boards, copy] })) {
      setEditing(false);
      setExpandedCardId(undefined);
      filters.clear();
      message.success(t(labels + "duplicated", { name: copy.name }));
    }
  }
  const boardTheme: BoardTheme = board.theme ?? "bento";
  function setBoardTheme(theme: BoardTheme) {
    if (theme === boardTheme) return;
    update({ theme });
  }
  const canUndoLayout =
    !!undoLayout &&
    undoLayout.boardId === board.id &&
    sameCardLayout(cards, undoLayout.applied);
  function applyAutoLayout(preset: LayoutPreset) {
    const next = autoLayoutCards(cards, preset, datasets);
    if (sameCardLayout(cards, next)) {
      message.info(t("boards.layout.alreadyBalanced"));
      return;
    }
    if (update({ cards: next })) {
      setUndoLayout({ boardId: board.id, previous: cards, applied: next });
      message.success(
        t("boards.layout.applied", {
          preset: t("boards.layout." + preset),
        }),
      );
    }
  }
  function revertAutoLayout() {
    if (!canUndoLayout || !undoLayout) return;
    if (update({ cards: undoLayout.previous })) {
      setUndoLayout(undefined);
      message.info(t("boards.layout.undone"));
    }
  }
  const layoutMenuItems = layoutPresets.map((preset) => ({
    key: preset,
    label: (
      <div className={styles.layoutOption}>
        <strong>{t("boards.layout." + preset)}</strong>
        <span>{t("boards.layout." + preset + "Hint")}</span>
      </div>
    ),
    onClick: () => applyAutoLayout(preset),
  }));
  const displayCards = resize
    ? cards.map((c) => (c.id === resize.id ? { ...c, width: resize.width } : c))
    : cards;
  const visualSpans = resolveVisualSpans(displayCards, !editing);

  const manage = (
    <>
      <Badge count={monitoring.unread} size="small" offset={[-2, 1]}>
        <Button
          type="text"
          aria-label={t("boards.monitor.title")}
          icon={<BellRing size={16} />}
          onClick={() => openMetrics()}
        >
          {t("boards.monitor.title")}
        </Button>
      </Badge>
      <Button
        type="text"
        aria-label={t("boards.sharing.title")}
        icon={<UsersRound size={16} />}
        onClick={() => setSharing({})}
      >
        {t("boards.sharing.title")}
      </Button>
    </>
  );
  const actions = (
    <div className={styles.actions}>
      {!mobile && manage}
      {active && (
        <Tooltip title={t(labels + "autoHint")}>
          <Select
            aria-label={t(labels + "auto")}
            className={styles.auto}
            variant="borderless"
            value={board.refreshMinutes}
            onChange={(refreshMinutes) => update({ refreshMinutes })}
            options={refreshOptions.map((value) => ({
              value,
              label: t(
                labels +
                  (value === 0
                    ? "manual"
                    : value === 60
                    ? "everyHour"
                    : "every"),
                { minutes: value },
              ),
            }))}
          />
        </Tooltip>
      )}
      {active && (
        <Button
          aria-label={t(labels + "refresh")}
          loading={refreshing}
          icon={<RefreshCw size={15} />}
          onClick={refresh}
        >
          {mobile ? null : t(labels + (refreshing ? "refreshing" : "refresh"))}
        </Button>
      )}
    </div>
  );

  return (
    <PageShell title={t(labels + "title")} actions={actions}>
      <div className={styles.page}>
        {mobile && <div className={styles.actions}>{manage}</div>}
        {monitorChat && (
          <MonitorConversation
            {...monitorChat}
            onClose={() => setMonitorChat(undefined)}
          />
        )}
        {monitorDialog && studioData && (
          <MonitorCenter
            board={board}
            datasets={studioData}
            monitors={monitoring.monitors}
            failed={monitoring.failed}
            reload={monitoring.reload}
            onChat={(initialCardId, rule) => {
              const selected = rule
                ? state.boards.find((b) => b.id === rule.boardId)
                : board;
              if (
                !selected ||
                (rule &&
                  !selected.cards.some((c) => matchesSource(rule, c, selected)))
              ) {
                message.warning(t("boards.monitorChat.conflict"));
                return;
              }
              setMonitorDialog(undefined);
              setMonitorChat({
                board: selected,
                initialCardId,
                initialMonitorId: rule?.id,
              });
            }}
            {...monitorDialog}
            onClose={() => setMonitorDialog(undefined)}
          />
        )}
        {/* Keep a currently open formula draft when viewing an incoming notification. */}
        {noticeView && studioData && (
          <MonitorCenter
            key={noticeView}
            board={board}
            datasets={studioData}
            monitors={monitoring.monitors}
            failed={monitoring.failed}
            reload={monitoring.reload}
            initialEvents
            onClose={() => setNoticeView(undefined)}
          />
        )}
        {sharing && (
          <Collaboration
            board={board}
            {...sharing}
            onClose={() => setSharing(undefined)}
          />
        )}
        {board.page && (
          <MonitorStatus
            monitors={monitoring.monitors.filter((m) =>
              cards.some((c) => matchesSource(m, c, board)),
            )}
            onOpen={() => openMetrics()}
          />
        )}
        <div className={styles.toolbar}>
          <div className={styles.actions}>
            <Dropdown
              trigger={["click"]}
              menu={{
                selectable: true,
                selectedKeys: [board.id],
                items: [
                  ...state.boards.map((item) => ({
                    key: item.id,
                    label: item.name,
                    icon: item.page ? (
                      <CodeXml size={15} />
                    ) : (
                      <LayoutGrid size={15} />
                    ),
                  })),
                  { type: "divider" as const },
                  {
                    key: "__new__",
                    label: t(labels + "new"),
                    icon: <CirclePlus size={15} />,
                  },
                ],
                onClick: ({ key }) => {
                  if (key === "__new__") {
                    setName("");
                    setNaming("new");
                  } else if (save({ ...state, activeId: key })) {
                    setEditing(false);
                  }
                },
              }}
            >
              <Button
                type="text"
                className={styles.boardName}
                icon={
                  <span className={styles.boardIcon}>
                    {board.page ? (
                      <CodeXml size={15} />
                    ) : (
                      <LayoutGrid size={15} />
                    )}
                  </span>
                }
              >
                <span className={styles.boardTitle}>{board.name}</span>
                {!board.page && cards.length > 0 && (
                  <span className={styles.boardCount}>{cards.length}</span>
                )}
                <ChevronDown size={14} />
              </Button>
            </Dropdown>
            <Dropdown
              trigger={["click"]}
              menu={{
                items: [
                  {
                    key: "rename",
                    label: t(labels + "rename"),
                    icon: <Pencil size={14} />,
                  },
                  {
                    key: "duplicate",
                    label: t(labels + "duplicate"),
                    icon: <Copy size={14} />,
                  },
                  {
                    key: "remove",
                    label: t(labels + "remove"),
                    icon: <Trash2 size={14} />,
                    danger: true,
                    disabled: state.boards.length === 1,
                  },
                ],
                onClick: ({ key }) => {
                  if (key === "remove") confirmDelete();
                  else if (key === "duplicate") duplicateCurrentBoard();
                  else {
                    setNaming("rename");
                    setName(board.name);
                  }
                },
              }}
            >
              <Button
                aria-label={t(labels + "boardMenu")}
                type="text"
                icon={<Ellipsis size={17} />}
              />
            </Dropdown>
          </div>
          <div className={styles.actions}>
            {board.page ? (
              <>
                {undoPage &&
                  JSON.stringify(undoPage.applied) ===
                    JSON.stringify(board) && (
                    <Button
                      icon={<Undo2 size={15} />}
                      onClick={() => {
                        if (
                          !duplicate(undoPage.previous.name, board.id) &&
                          update(undoPage.previous)
                        )
                          setUndoPage(undefined);
                      }}
                    >
                      {t("boards.studio.undo")}
                    </Button>
                  )}
                <Button onClick={() => openPage()}>
                  {t("boards.studio.newPage")}
                </Button>
                <Button
                  icon={<CodeXml size={15} />}
                  type="primary"
                  onClick={() => openPage("", true)}
                >
                  {t("boards.studio.editPage")}
                </Button>
              </>
            ) : (
              <>
                <div
                  className={styles.skinSwitcher}
                  role="group"
                  aria-label={t("boards.themes.label")}
                >
                  {boardThemes.map((skin) => {
                    const activeSkin = boardTheme === skin;
                    const label = t("boards.themes." + skin);
                    return (
                      <Tooltip
                        key={skin}
                        title={t("boards.themes." + skin + "Hint")}
                      >
                        <button
                          type="button"
                          aria-label={label}
                          aria-pressed={activeSkin}
                          data-skin={skin}
                          className={[
                            styles.skinChip,
                            activeSkin && styles.skinActive,
                          ]
                            .filter(Boolean)
                            .join(" ")}
                          onClick={() => setBoardTheme(skin)}
                        >
                          <span
                            className={styles.skinSwatch}
                            aria-hidden="true"
                          />
                        </button>
                      </Tooltip>
                    );
                  })}
                </div>
                {canUndoLayout && !editing && (
                  <Button icon={<Undo2 size={15} />} onClick={revertAutoLayout}>
                    {t("boards.layout.undo")}
                  </Button>
                )}
                {cards.length > 0 &&
                  !editing &&
                  (mobile ? (
                    <Dropdown
                      trigger={["click"]}
                      menu={{ items: layoutMenuItems }}
                    >
                      <Button
                        aria-label={t("boards.layout.auto")}
                        icon={<AutoLayoutIcon size={15} />}
                      >
                        {t("boards.layout.auto")} <ChevronDown size={12} />
                      </Button>
                    </Dropdown>
                  ) : (
                    <Space.Compact>
                      <Tooltip title={t("boards.layout.autoHint")}>
                        <Button
                          icon={<AutoLayoutIcon size={15} />}
                          onClick={() => applyAutoLayout("smart")}
                        >
                          {t("boards.layout.auto")}
                        </Button>
                      </Tooltip>
                      <Dropdown
                        trigger={["click"]}
                        placement="bottomRight"
                        menu={{ items: layoutMenuItems }}
                      >
                        <Button
                          aria-label={t("boards.layout.presets")}
                          icon={<ChevronDown size={14} />}
                        />
                      </Dropdown>
                    </Space.Compact>
                  ))}
                {cards.length > 0 && (
                  <Button
                    type={editing ? "primary" : "default"}
                    icon={
                      editing ? <Check size={15} /> : <Settings2 size={15} />
                    }
                    onClick={() => setEditing(!editing)}
                  >
                    {t(labels + (editing ? "finish" : "edit"))}
                  </Button>
                )}
                <Space.Compact>
                  <Button
                    type="primary"
                    icon={<Plus size={16} />}
                    onClick={() => setEditor("add")}
                  >
                    {t(labels + "addCard")}
                  </Button>
                  <Dropdown
                    trigger={["click"]}
                    placement="bottomRight"
                    menu={{
                      items: [
                        ...smartItems(),
                        { type: "divider" as const },
                        {
                          key: "studioPage",
                          label: t("boards.studio.launch"),
                          icon: <CodeXml size={15} />,
                          onClick: () => openPage(),
                        },
                      ],
                    }}
                  >
                    <Button
                      type="primary"
                      aria-label={t("boards.smart.menu")}
                      icon={<ChevronDown size={14} />}
                    />
                  </Dropdown>
                </Space.Compact>
              </>
            )}
          </div>
        </div>
        {pageStudio && studioData && (
          <Suspense fallback={t("common.loading")}>
            <BoardPageStudio
              board={pageStudio.base}
              datasets={studioData}
              loading={refreshing}
              initialPrompt={pageStudio.prompt}
              editing={pageStudio.editing}
              onClose={() => setPageStudio(undefined)}
              onSave={savePage}
            />
          </Suspense>
        )}
        {!board.page &&
          (promptHidden ? (
            <button
              type="button"
              className={styles.promptCollapsedBar}
              aria-label={t(labels + "showPrompt")}
              onClick={() => {
                togglePrompt(false);
                requestAnimationFrame(() => promptInput.current?.focus());
              }}
            >
              <span>
                <PromptIcon size={14} />
                {t(labels + "showPrompt")}
              </span>
              <ChevronDown size={15} aria-hidden="true" />
            </button>
          ) : (
            <BoardPrompt
              onPage={openPage}
              onCollapse={() => togglePrompt(true)}
              key={board.id}
              input={promptInput}
              onBusy={setPlanning}
              onCode={openCode}
              editMode={editMode}
              onEditMode={setEditMode}
              onMonitor={(initialPrompt) =>
                setMonitorChat({ board, initialPrompt })
              }
              onEdit={(initialPrompt) => setConversation({ initialPrompt })}
              timeZone={timeZone}
              onAccept={(proposal, append) =>
                append
                  ? update({ cards: [...cards, ...proposal.cards] })
                  : create({
                      name: proposal.name.trim(),
                      cards: proposal.cards,
                      refreshMinutes: proposal.refreshMinutes,
                    })
              }
            />
          ))}
        <BoardFilters filters={filters} />
        {point && datasets[point.cardId] && (
          <AskData
            point={point}
            board={board}
            datasets={datasets}
            onClose={() => setPoint(undefined)}
            onLink={
              filters.canLink(point)
                ? () => {
                    filters.link(point);
                    setPoint(undefined);
                  }
                : undefined
            }
            onPin={
              board.page
                ? undefined
                : (initialCardId, initialPrompt) => {
                    setPoint(undefined);
                    setStudio({
                      kind: "analysis",
                      initialCardId,
                      initialPrompt,
                    });
                  }
            }
          />
        )}
        {studio && (
          <SmartEditor
            {...studio}
            board={board}
            datasets={datasets}
            onCancel={() => setStudio(undefined)}
            onSave={(next) => {
              if (studio.card && !cards.some((c) => c.id === studio.card?.id)) {
                message.warning(t("boards.edit.conflict"));
                return;
              }
              if (
                update({
                  cards: studio.card
                    ? cards.map((c) => (c.id === next.id ? next : c))
                    : [...cards, next],
                })
              ) {
                setStudio(undefined);
                requestAnimationFrame(() => jump(next.id));
              }
            }}
          />
        )}
        {conversation && (
          <BoardEditDialog
            {...conversation}
            initialBoardId={board.id}
            onClose={() => setConversation(undefined)}
          />
        )}
        {error && (
          <Alert
            type="error"
            showIcon
            message={t(labels + "error")}
            action={
              <Button size="small" onClick={refresh} disabled={refreshing}>
                {t(labels + "retry")}
              </Button>
            }
          />
        )}
        {board.page ? (
          <SavedPage
            board={board}
            datasets={datasets}
            loading={refreshing}
            onPoint={openPoint}
          />
        ) : (
          <>
            {editing && cards.length > 0 && (
              <div className={styles.editBar} role="status">
                <div className={styles.editTip}>
                  <AutoLayoutIcon size={15} />
                  <span>{t("boards.layout.editHint")}</span>
                </div>
                <div className={styles.actions}>
                  {layoutPresets.map((preset) => (
                    <Button
                      key={preset}
                      size="small"
                      onClick={() => applyAutoLayout(preset)}
                    >
                      {t("boards.layout." + preset)}
                    </Button>
                  ))}
                  {canUndoLayout && (
                    <Button
                      size="small"
                      type="text"
                      icon={<Undo2 size={14} />}
                      onClick={revertAutoLayout}
                    >
                      {t("boards.layout.undo")}
                    </Button>
                  )}
                </div>
              </div>
            )}
            <div className={styles.canvas} data-board-theme={boardTheme}>
              {!cards.length && (
                <div className={styles.emptyState}>
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={t(labels + "empty")}
                  />
                </div>
              )}
              <div className={styles.grid} ref={gridRef}>
                {cards.map((card, index) => {
                  const shown = filters.cards[index];
                  const title = cardTitle(card, t(labels + card.type));
                  const CardIcon = cardIcons[card.type];
                  const span = visualSpans[index];
                  const activeResize =
                    resize?.id === card.id ? resize : undefined;
                  const liveWidth = activeResize
                    ? activeResize.width
                    : card.width;
                  const liveHeight = activeResize
                    ? activeResize.height
                    : card.height;
                  const open = (selection: BoardPoint) =>
                    openPoint(card, selection);
                  const busy = card.recipe
                    ? !dynamic.has(card.recipe)
                    : card.metrics.some((metric) =>
                        pending.includes(metricSources[metric]),
                      );
                  return (
                    <section
                      key={card.id}
                      aria-label={title}
                      data-kind={card.type}
                      data-slot={cardSlot(card.id)}
                      data-sized={liveHeight != null ? "true" : undefined}
                      style={
                        liveHeight != null ? { height: liveHeight } : undefined
                      }
                      tabIndex={-1}
                      ref={(el) => {
                        if (el) sections.current.set(card.id, el);
                        else sections.current.delete(card.id);
                      }}
                      className={[
                        styles.card,
                        styles["span" + span],
                        editing && styles.editing,
                        activeResize && styles.resizing,
                        over === card.id && styles.over,
                      ]
                        .filter(Boolean)
                        .join(" ")}
                      draggable={editing && !resize}
                      onDragStart={(e) => {
                        drag.current = card.id;
                        e.dataTransfer.setData("text/plain", card.id);
                        e.dataTransfer.effectAllowed = "move";
                      }}
                      onDragOver={(e) => {
                        if (editing && drag.current) {
                          e.preventDefault();
                          setOver(card.id);
                        }
                      }}
                      onDragEnd={stopDrag}
                      onDrop={(e) => {
                        if (!editing || !drag.current) return;
                        e.preventDefault();
                        move(
                          cards.findIndex((item) => item.id === drag.current),
                          index,
                        );
                        stopDrag();
                      }}
                    >
                      <header className={styles.cardHead}>
                        {editing ? (
                          <span
                            className={styles.dragHandle}
                            title={t(labels + "drag")}
                          >
                            <GripVertical size={15} />
                          </span>
                        ) : (
                          <span className={styles.cardBadge} aria-hidden="true">
                            <CardIcon size={14} />
                          </span>
                        )}
                        <h3>{title}</h3>
                        {editing && (
                          <div className={styles.editControls}>
                            <Button
                              type="text"
                              size="small"
                              aria-label={t(labels + "moveBefore")}
                              title={t(labels + "moveBefore")}
                              icon={<ArrowLeft size={14} />}
                              disabled={index === 0}
                              onClick={() => move(index, index - 1)}
                            />
                            <Button
                              type="text"
                              size="small"
                              aria-label={t(labels + "moveAfter")}
                              title={t(labels + "moveAfter")}
                              icon={<ArrowRight size={14} />}
                              disabled={index === cards.length - 1}
                              onClick={() => move(index, index + 1)}
                            />
                            <div
                              className={styles.widthPicker}
                              role="group"
                              aria-label={t(labels + "width")}
                            >
                              {([1, 2, 3] as const).map((w) => (
                                <button
                                  key={w}
                                  type="button"
                                  aria-pressed={card.width === w}
                                  className={
                                    card.width === w
                                      ? styles.widthActive
                                      : undefined
                                  }
                                  onClick={() =>
                                    card.width !== w &&
                                    update({
                                      cards: cards.map((item) =>
                                        item.id === card.id
                                          ? { ...item, width: w }
                                          : item,
                                      ),
                                    })
                                  }
                                >
                                  {t(labels + "width" + w)}
                                </button>
                              ))}
                            </div>
                          </div>
                        )}
                        {!editing && (
                          <Tooltip title={t(labels + "expandCard")}>
                            <Button
                              className={styles.cardMenuBtn}
                              type="text"
                              size="small"
                              aria-label={t(labels + "expandCard")}
                              icon={<Maximize2 size={14} />}
                              onClick={() => setExpandedCardId(card.id)}
                            />
                          </Tooltip>
                        )}
                        <Dropdown
                          trigger={["click"]}
                          menu={{
                            items: [
                              {
                                key: "expand",
                                icon: <Maximize2 size={14} />,
                                label: t(labels + "expandCard"),
                              },
                              ...(canRefreshCard(card)
                                ? [
                                    {
                                      key: "refreshCard",
                                      icon: <RefreshCw size={14} />,
                                      label: t(labels + "refreshCard"),
                                    },
                                  ]
                                : []),
                              ...(card.height != null
                                ? [
                                    {
                                      key: "resetHeight",
                                      icon: <RotateCcw size={14} />,
                                      label: t(labels + "resetHeight"),
                                    },
                                  ]
                                : []),
                              {
                                key: "editWithAssistant",
                                icon: <SlidersHorizontal size={14} />,
                                label: t("boards.edit.action"),
                              },
                              {
                                key: "edit",
                                icon: <Pencil size={14} />,
                                label: t(labels + "editCard"),
                              },
                              ...(card.recipe ||
                              card.metrics.length ||
                              (card.type === "widget" &&
                                card.smart?.sourceIds.length)
                                ? [
                                    {
                                      key: "monitor",
                                      label: t("boards.monitor.title"),
                                      icon: <BellRing size={14} />,
                                    },
                                  ]
                                : []),
                              ...(card.metrics.length || card.recipe
                                ? [
                                    {
                                      key: "share",
                                      label: t("boards.sharing.shareCard"),
                                      icon: <UsersRound size={14} />,
                                    },
                                    {
                                      key: "addSmart",
                                      label: t("boards.smart.fromCard"),
                                      icon: <WidgetIcon size={14} />,
                                      children: smartItems(card.id),
                                    },
                                  ]
                                : []),
                              {
                                key: "delete",
                                icon: <Trash2 size={14} />,
                                label: t(labels + "removeCard"),
                                danger: true,
                              },
                            ],
                            onClick: ({ key }) => {
                              if (key === "expand") setExpandedCardId(card.id);
                              else if (key === "refreshCard") refreshCard(card);
                              else if (key === "resetHeight")
                                resetCardHeight(card.id);
                              else if (key === "monitor") openMetrics(card.id);
                              else if (key === "share")
                                setSharing({ initialCardId: card.id });
                              else if (key === "delete") confirmDelete(card);
                              else if (key === "editWithAssistant")
                                setConversation({ initialCardId: card.id });
                              else if (key === "edit") {
                                if (card.smart)
                                  setStudio({
                                    kind: card.type as SmartKind,
                                    card,
                                  });
                                else setEditor(card);
                              }
                            },
                          }}
                        >
                          <Button
                            className={styles.cardMenuBtn}
                            type="text"
                            size="small"
                            aria-label={t(labels + "cardMenu")}
                            icon={<Ellipsis size={16} />}
                          />
                        </Dropdown>
                      </header>
                      <MonitorStatus
                        monitors={monitoring.monitors.filter((m) =>
                          matchesSource(m, card, board),
                        )}
                        onOpen={() => openMetrics(card.id)}
                      />
                      {filters.notes[card.id] && (
                        <div className={styles.filterNote}>
                          {filters.notes[card.id]}
                        </div>
                      )}
                      {filters.excluded.has(card.id) ? null : card.smart ? (
                        <SmartCard
                          card={card}
                          board={board}
                          datasets={datasets}
                          loading={refreshing}
                          onPoint={open}
                          onRefresh={refresh}
                          onJump={jump}
                        />
                      ) : (
                        <BoardData
                          card={shown}
                          onPoint={editing ? undefined : open}
                          chartHeight={
                            liveHeight != null
                              ? Math.max(140, liveHeight - 135)
                              : undefined
                          }
                          query={
                            card.recipe
                              ? filters.dynamic.get(card.recipe)
                              : undefined
                          }
                          onExpanded={(next) => {
                            if (
                              update({
                                cards: cards.map((item) =>
                                  item.id === card.id
                                    ? { ...item, recipe: next.recipe }
                                    : item,
                                ),
                              })
                            )
                              keepExpanded(next);
                          }}
                          data={filters.data}
                          timeZone={timeZone}
                          loading={busy}
                        />
                      )}
                      {!mobile && (
                        <>
                          <div
                            className={styles.resizeRight}
                            title={t(labels + "resizeWidth")}
                            aria-label={t(labels + "resizeWidth")}
                            onPointerDown={(e) => startResize(e, card, "x")}
                          />
                          <div
                            className={styles.resizeBottom}
                            title={t(labels + "resizeHeight")}
                            aria-label={t(labels + "resizeHeight")}
                            onPointerDown={(e) => startResize(e, card, "y")}
                            onDoubleClick={() => resetCardHeight(card.id)}
                          />
                          <div
                            className={styles.resizeCorner}
                            title={t(labels + "resizeCard")}
                            aria-label={t(labels + "resizeCard")}
                            onPointerDown={(e) => startResize(e, card, "both")}
                            onDoubleClick={() => resetCardHeight(card.id)}
                          />
                        </>
                      )}
                      {activeResize && (
                        <div className={styles.resizeBadge} role="status">
                          {t(labels + "width" + liveWidth)} ·{" "}
                          {liveHeight != null
                            ? `${liveHeight}px`
                            : t(labels + "autoHeight")}
                        </div>
                      )}
                    </section>
                  );
                })}
              </div>
              {cards.some((card) => card.metrics.length > 0) && (
                <p className={styles.hint}>{t(labels + "periodHint")}</p>
              )}
            </div>
          </>
        )}
        {(() => {
          const expandedIndex = expandedCardId
            ? cards.findIndex((item) => item.id === expandedCardId)
            : -1;
          if (expandedIndex < 0 || board.page) return null;
          const expandedCard = cards[expandedIndex];
          const expandedShown = filters.cards[expandedIndex];
          const expandedTitle = cardTitle(
            expandedCard,
            t(labels + expandedCard.type),
          );
          const ExpandedIcon = cardIcons[expandedCard.type];
          const expandedBusy = expandedCard.recipe
            ? !dynamic.has(expandedCard.recipe)
            : expandedCard.metrics.some((metric) =>
                pending.includes(metricSources[metric]),
              );
          const expandedOpen = (selection: BoardPoint) =>
            openPoint(expandedCard, selection);
          return (
            <Modal
              open
              centered
              width="min(1120px, calc(100vw - 32px))"
              footer={null}
              onCancel={() => setExpandedCardId(undefined)}
              title={
                <div className={styles.expandTitle}>
                  <span className={styles.cardBadge} aria-hidden="true">
                    <ExpandedIcon size={14} />
                  </span>
                  <span>{expandedTitle}</span>
                  {canRefreshCard(expandedCard) && (
                    <Button
                      size="small"
                      type="text"
                      loading={
                        expandedBusy ||
                        (expandedCard.type === "widget" && refreshing)
                      }
                      icon={<RefreshCw size={14} />}
                      onClick={() => refreshCard(expandedCard)}
                    >
                      {t(labels + "refreshCard")}
                    </Button>
                  )}
                </div>
              }
            >
              <div
                className={styles.expandBody}
                data-kind={expandedCard.type}
                data-slot={cardSlot(expandedCard.id)}
                data-board-theme={boardTheme}
              >
                <MonitorStatus
                  monitors={monitoring.monitors.filter((m) =>
                    matchesSource(m, expandedCard, board),
                  )}
                  onOpen={() => openMetrics(expandedCard.id)}
                />
                {filters.notes[expandedCard.id] && (
                  <div className={styles.filterNote}>
                    {filters.notes[expandedCard.id]}
                  </div>
                )}
                {filters.excluded.has(
                  expandedCard.id,
                ) ? null : expandedCard.smart ? (
                  <SmartCard
                    card={expandedCard}
                    board={board}
                    datasets={datasets}
                    loading={refreshing}
                    onPoint={expandedOpen}
                    onRefresh={refresh}
                    onJump={(id) => {
                      setExpandedCardId(undefined);
                      jump(id);
                    }}
                  />
                ) : (
                  <BoardData
                    card={expandedShown}
                    onPoint={expandedOpen}
                    expanded
                    query={
                      expandedCard.recipe
                        ? filters.dynamic.get(expandedCard.recipe)
                        : undefined
                    }
                    onExpanded={(next) => {
                      if (
                        update({
                          cards: cards.map((item) =>
                            item.id === expandedCard.id
                              ? { ...item, recipe: next.recipe }
                              : item,
                          ),
                        })
                      )
                        keepExpanded(next);
                    }}
                    data={filters.data}
                    timeZone={timeZone}
                    loading={expandedBusy}
                  />
                )}
              </div>
            </Modal>
          );
        })()}
        {editor && (
          <CardEditor
            card={editor === "add" ? undefined : editor}
            onCancel={() => setEditor(undefined)}
            onCustom={() => {
              setEditor(undefined);
              togglePrompt(false);
              setEditMode(false);
              requestAnimationFrame(() => {
                promptInput.current?.focus();
                promptInput.current?.input?.scrollIntoView?.({
                  block: "center",
                });
              });
            }}
            onSave={(card) => {
              if (
                update({
                  cards:
                    editor === "add"
                      ? [...cards, card]
                      : cards.map((item) =>
                          item.id === card.id ? card : item,
                        ),
                })
              )
                setEditor(undefined);
            }}
          />
        )}
        {naming && (
          <Modal
            open
            title={t(labels + naming)}
            onCancel={() => setNaming(undefined)}
            onOk={submitName}
            okText={t(labels + "confirm")}
            cancelText={t(labels + "cancel")}
            okButtonProps={{ disabled: !name.trim() }}
          >
            <Input
              autoFocus
              aria-label={t(labels + "name")}
              placeholder={t(labels + "name")}
              value={name}
              maxLength={60}
              onChange={(e) => setName(e.target.value)}
              onPressEnter={(e) => {
                if (!e.nativeEvent.isComposing) submitName();
              }}
            />
          </Modal>
        )}
      </div>
    </PageShell>
  );
}

export default function Boards() {
  const user = useCurrentUser();
  return user ? <Workspace key={`${user.id}:${user.username}`} /> : null;
}
