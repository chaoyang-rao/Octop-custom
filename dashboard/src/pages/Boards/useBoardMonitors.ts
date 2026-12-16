import { useCallback, useEffect, useRef, useState } from "react";
import { boardMonitorsApi } from "../../api/modules/boardMonitors";
import type { BoardMonitor } from "../../api/types/boardMonitors";
import type { Board, BoardCard, BoardState } from "./types";

function source(card: BoardCard, board: Board) {
  return card.type === "widget" && !card.recipe
    ? board.cards.find((c) => c.id === card.smart?.sourceIds[0])
    : card;
}

export function matchesSource(m: BoardMonitor, card: BoardCard, board: Board) {
  const data = source(card, board);
  return (
    m.boardId === board.id &&
    m.cardId === card.id &&
    data &&
    (m.recipe || "") === (data.recipe || "") &&
    m.metrics.join(",") === data.metrics.join(",")
  );
}

// Only reconcile bindings explicitly changed in this browser. Another device
// can legitimately have a completely different set of local boards.
export function removedSources(previous: BoardState, next: BoardState) {
  const removed: { card: BoardCard; board: Board }[] = [];
  for (const board of previous.boards) {
    const after = next.boards.find((b) => b.id === board.id);
    if (after?.cards === board.cards) continue;
    for (const card of board.cards) {
      const original = source(card, board);
      if (!original?.recipe && !original?.metrics.length) continue;
      const updated = after?.cards.find((c) => c.id === card.id);
      const bound = updated && after && source(updated, after);
      if (
        !bound ||
        bound.recipe !== original.recipe ||
        bound.metrics.join(",") !== original.metrics.join(",")
      ) {
        removed.push({ card, board });
      }
    }
  }
  return removed;
}

export async function pauseRemoved(previous: BoardState, next: BoardState) {
  const removed = removedSources(previous, next);
  if (!removed.length) return 0;
  const affected = (await boardMonitorsApi.list()).filter(
    (m) =>
      m.enabled &&
      removed.some(({ board, card }) => matchesSource(m, card, board)),
  );
  await Promise.all(affected.map((m) => boardMonitorsApi.toggle(m.id, false)));
  if (affected.length) window.dispatchEvent(new Event("octop:board-notice"));
  return affected.length;
}

export function useBoardMonitors() {
  const [monitors, setMonitors] = useState<BoardMonitor[]>([]);
  const [failed, setFailed] = useState(false);
  const serial = useRef(0);
  const reload = useCallback(async () => {
    const id = ++serial.current;
    try {
      const data = await boardMonitorsApi.list();
      if (id === serial.current) {
        setMonitors(data);
        setFailed(false);
      }
    } catch {
      if (id === serial.current) {
        setMonitors([]);
        setFailed(true);
      }
    }
  }, []);
  useEffect(() => {
    const poll = (event?: Event) => {
      if (event instanceof CustomEvent && event.detail === "monitor-center")
        return;
      if (!document.hidden) void reload();
    };
    poll();
    const interval = window.setInterval(poll, 15000);
    window.addEventListener("octop:board-notice", poll);
    document.addEventListener("visibilitychange", poll);
    return () => {
      window.clearInterval(interval);
      window.removeEventListener("octop:board-notice", poll);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [reload]);
  return {
    monitors,
    reload,
    failed,
    unread: monitors.reduce(
      (n, m) => n + m.events.filter((e) => !e.read).length,
      0,
    ),
  };
}
