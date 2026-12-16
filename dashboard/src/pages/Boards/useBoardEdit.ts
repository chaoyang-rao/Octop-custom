import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { previewBoardEdit } from "../../api/modules/boards";
import type { BoardEdit } from "../../api/types/boards";
import { cardTitle } from "./BoardData";
import { metricLabel, useBoards } from "./model";
import {
  refreshOptions,
  type Board,
  type BoardCard,
  type DynamicCard,
} from "./types";
import i18n from "../../i18n";

type Props = {
  initialBoardId?: string;
  initialPrompt?: string;
  initialCardId?: string;
};
type Turn = { role: "user" | "assistant"; text: string };
type Draft = {
  base: Board;
  board: Board;
  changes: string[];
  samples: Record<string, DynamicCard>;
  changedIds: string[];
};
const same = (a: unknown, b: unknown) =>
  JSON.stringify(a) === JSON.stringify(b);
const copy = (key: string, args: Record<string, string | number> = {}) =>
  i18n.t("boards.edit." + key, args);
function label(card: BoardCard) {
  return cardTitle(card, i18n.t("boards.page." + card.type));
}

// Positions are final, one-based slots. Cards omitted from the edit retain their relative order.
export function applyBoardEdit(base: Board, edit: BoardEdit): Board {
  const patches = new Map(edit.updates.map((item) => [item.id, item]));
  const count =
    base.cards.length - edit.updates.filter((item) => item.remove).length;
  const slots = new Map<number, BoardCard>();
  const rest: BoardCard[] = [];
  if (patches.size !== edit.updates.length) throw new Error("Repeated edit");
  for (const card of base.cards) {
    const patch = patches.get(card.id);
    if (!patch) {
      rest.push(card);
      continue;
    }
    patches.delete(card.id);
    if (patch.remove) continue;
    const next = { ...card };
    if (patch.data) {
      next.recipe = patch.data.recipe;
      next.metrics = [];
      next.title = patch.data.title;
      next.type = patch.data.type;
    }
    if (patch.title) next.title = patch.title;
    if (patch.type) next.type = patch.type;
    if (patch.width) next.width = patch.width;
    if (patch.position != null) {
      if (
        patch.position < 1 ||
        patch.position > count ||
        slots.has(patch.position)
      )
        throw new Error("Invalid position");
      slots.set(patch.position, next);
    } else rest.push(next);
  }
  if (patches.size) throw new Error("Unknown card");
  let offset = 0;
  const cards = Array.from(
    { length: count },
    (_, i) => slots.get(i + 1) ?? rest[offset++],
  );
  const minutes = edit.refreshMinutes;
  return {
    ...base,
    name: edit.name || base.name,
    refreshMinutes:
      minutes != null && refreshOptions.includes(minutes)
        ? minutes
        : base.refreshMinutes,
    cards,
  };
}

function summarize(
  base: Board,
  board: Board,
  samples: Draft["samples"],
  targets: Set<string>,
): Draft {
  const changes: string[] = [];
  const changedIds: string[] = [];
  if (base.name !== board.name)
    changes.push(copy("renamed", { name: board.name }));
  if (base.refreshMinutes !== board.refreshMinutes)
    changes.push(
      copy("refreshChanged", {
        value: board.refreshMinutes
          ? i18n.t("boards.page.every", { minutes: board.refreshMinutes })
          : i18n.t("boards.page.manual"),
      }),
    );
  const next = new Map(
    board.cards.map((card, index) => [card.id, { card, index }]),
  );
  for (const [i, old] of base.cards.entries()) {
    const match = next.get(old.id);
    if (!match) {
      changes.push(copy("removedCard", { title: label(old) }));
      changedIds.push(old.id);
      continue;
    }
    const { card, index } = match;
    const details: string[] = [];
    if (label(card) !== label(old))
      details.push(copy("renamed", { name: label(card) }));
    if (old.type !== card.type)
      details.push(i18n.t("boards.page." + card.type));
    if (old.width !== card.width)
      details.push(i18n.t("boards.page.width" + card.width));
    if (old.recipe !== card.recipe) details.push(copy("sourceChanged"));
    if (i !== index && targets.has(card.id))
      details.push(copy("moved", { from: i + 1, to: index + 1 }));
    if (details.length) {
      changedIds.push(card.id);
      changes.push(label(old) + " · " + details.join(" · "));
    }
  }
  return { base, board, changes, changedIds, samples };
}

export function useBoardEdit({
  initialBoardId,
  initialPrompt,
  initialCardId,
}: Props) {
  const { t } = useTranslation();
  const [state, save] = useBoards();
  const [id, setId] = useState(initialBoardId ?? state.activeId);
  const board = state.boards.find((b) => b.id === id && !b.page);
  const [focusId, selectCard] = useState<string | undefined>(initialCardId);
  const [messages, setMessages] = useState<Turn[]>([]);
  const [preview, setPreview] = useState<Draft>();
  const [previous, setPrevious] = useState<{ base: Board; applied: Board }>();
  const [busy, setBusy] = useState(false);
  const running = useRef<AbortController>();
  const current = useRef(board);
  current.current = board;
  function reply(text: string) {
    setMessages((list) => [...list, { role: "assistant", text }]);
  }
  function cancelRequest() {
    running.current?.abort();
    running.current = undefined;
    setBusy(false);
  }
  function selectBoard(next: string) {
    cancelRequest();
    setId(next);
    selectCard(undefined);
    setMessages([]);
    setPrevious(undefined);
    setPreview(undefined);
  }
  function discard() {
    cancelRequest();
    setPreview(undefined);
    reply(copy("discarded"));
  }
  function conflict() {
    setPreview(undefined);
    setPrevious(undefined);
    selectCard(undefined);
    reply(copy("conflict"));
  }
  async function send(prompt: string) {
    const text = prompt.trim();
    if (!board || !text || running.current) return;
    if (preview && !same(preview.base, board)) {
      conflict();
      return;
    }
    if (
      preview &&
      /^(确认|确认应用|应用修改|确认保存|apply|confirm)[。！!]?$/i.test(text)
    ) {
      apply();
      return;
    }
    if (
      preview &&
      /^(取消|取消修改|放弃修改|cancel|discard)[。！!]?$/i.test(text)
    ) {
      discard();
      return;
    }
    if (
      previous &&
      !preview &&
      /^(撤销|撤回|撤销修改|撤销上次修改|undo)[。！!]?$/i.test(text)
    ) {
      undo();
      return;
    }
    const input = preview?.board ?? board;
    const ctrl = new AbortController();
    running.current = ctrl;
    setBusy(true);
    setMessages((list) => [...list, { role: "user", text }]);
    try {
      const edit = await previewBoardEdit(
        {
          prompt: text,
          name: input.name,
          refreshMinutes: input.refreshMinutes,
          focusId,
          history: messages
            .filter((m) => m.role === "user")
            .slice(-5)
            .map((m) => m.text),
          cards: input.cards.map((card) => ({
            id: card.id,
            title: label(card),
            type: card.type,
            width: card.width,
            metrics: card.metrics.map(metricLabel),
            recipe: card.recipe,
          })),
        },
        ctrl.signal,
      );
      if (ctrl.signal.aborted) return;
      if (!same(current.current, board)) {
        conflict();
        return;
      }
      if (edit.question) {
        reply(edit.question);
        return;
      }
      const next = applyBoardEdit(input, edit);
      const samples = { ...preview?.samples };
      for (const item of edit.updates) {
        if (item.data) samples[item.id] = item.data;
        if (item.remove) delete samples[item.id];
      }
      const targets = new Set(preview?.changedIds);
      edit.updates.forEach((item) => targets.add(item.id));
      const draft = summarize(board, next, samples, targets);
      const affected = edit.updates.filter((change) => !change.remove);
      if (edit.updates.length)
        selectCard(affected.length === 1 ? affected[0].id : undefined);
      setPreview(draft.changes.length ? draft : undefined);
      reply(draft.changes.length ? copy("proposed") : copy("noChange"));
    } catch {
      if (!ctrl.signal.aborted) reply(copy("failed"));
    } finally {
      if (running.current === ctrl) {
        running.current = undefined;
        setBusy(false);
      }
    }
  }
  const start = useRef(() => initialPrompt && send(initialPrompt));
  useEffect(() => {
    // A chat handoff runs once, including under StrictMode's initial remount.
    const timer = window.setTimeout(() => void start.current(), 0);
    return () => {
      window.clearTimeout(timer);
      running.current?.abort();
    };
  }, []);

  function storeBoard(next: Board) {
    if (state.boards.some((b) => b.id !== next.id && b.name === next.name)) {
      reply(t("boardChat.duplicate"));
      return false;
    }
    return save({
      activeId: id,
      boards: state.boards.map((b) => (b.id === id ? next : b)),
    });
  }
  function apply() {
    if (!preview || busy || !board) return;
    if (!same(board, preview.base)) {
      conflict();
      return;
    }
    if (!storeBoard(preview.board)) return;
    setPrevious({ base: board, applied: preview.board });
    setPreview(undefined);
    reply(copy("changed"));
  }
  function undo() {
    if (!previous || busy || preview) return;
    if (!same(board, previous.applied)) {
      conflict();
      return;
    }
    if (!storeBoard(previous.base)) return;
    selectCard(undefined);
    setPrevious(undefined);
    reply(copy("undone"));
  }
  function expandSample(cardId: string, next: DynamicCard) {
    setPreview((prev) =>
      !prev
        ? prev
        : {
            ...prev,
            board: {
              ...prev.board,
              cards: prev.board.cards.map((c) =>
                c.id === cardId ? { ...c, recipe: next.recipe } : c,
              ),
            },
            samples: { ...prev.samples, [cardId]: next },
          },
    );
  }
  return {
    boards: state.boards.filter((item) => !item.page),
    board,
    focusId,
    selectBoard,
    selectCard,
    messages,
    busy,
    send,
    cancelRequest,
    preview,
    apply,
    discard,
    undo,
    canUndo: !!previous && !busy && !preview && same(board, previous.applied),
    expandSample,
  };
}
