import { useTranslation } from "react-i18next";
import { Alert, Skeleton } from "antd";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerIsoDateTime } from "../../utils/formatMessageTime";
import BoardPageRuntime from "./BoardPageRuntime";
import { pageTables } from "./pageModel";
import type { Board, BoardTable, BoardCard, BoardPoint } from "./types";
import styles from "./index.module.less";

interface Props {
  board: Board;
  datasets: Record<string, BoardTable>;
  loading: boolean;
  onPoint: (card: BoardCard, point: BoardPoint) => void;
}
export default function SavedPage({
  board,
  datasets,
  loading,
  onPoint,
}: Props) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  if (!board.page) return null;
  if (loading) return <Skeleton active title paragraph={{ rows: 6 }} />;
  const tables = pageTables(board.cards, datasets);
  const missing = Object.values(tables).filter((table) => !table.rows.length);
  return (
    <>
      {missing.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message={t("boards.studio.missing", {
            sources: missing.map((table) => table.title).join(" / "),
          })}
        />
      )}
      {(!board.cards.length || missing.length < board.cards.length) && (
        <BoardPageRuntime
          title={board.name}
          code={board.page.code}
          tables={tables}
          onPoint={(key, point) => {
            const card = board.cards.find(
              (item) => item.id === tables[key]?.id,
            );
            if (card && datasets[card.id]) onPoint(card, point);
          }}
        />
      )}
      {!!board.cards.length && (
        <details className={styles.pageTables}>
          <summary>
            {t("boards.studio.sourcesCount", { count: board.cards.length })}
          </summary>
          {Object.entries(tables).map(([key, table]) => (
            <div key={key}>
              <strong>
                {key} · {table.title}
              </strong>{" "}
              {table.source} ·{" "}
              {t("boards.studio.rows", { count: table.rows.length })}
              {table.scope && <div>{table.scope}</div>}
              {table.fetchedAt && (
                <div>
                  {t("boards.page.updated")}{" "}
                  {formatServerIsoDateTime(table.fetchedAt, timeZone)}
                </div>
              )}
              {table.warnings.map((warning, i) => (
                <div key={i}>{warning}</div>
              ))}
            </div>
          ))}
        </details>
      )}
    </>
  );
}
