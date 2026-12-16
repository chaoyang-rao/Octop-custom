import { WidgetDisplay } from "./CodeWidget";
import type { BoardPoint, BoardTable } from "./types";

type Props = {
  code: string;
  title: string;
  tables: Record<string, BoardTable>;
  onPoint?: (key: string, point: BoardPoint) => void;
  onReady?: (error: string | null, diagnostic?: string) => void;
};

export default function BoardPageRuntime({ title, tables, ...props }: Props) {
  return <WidgetDisplay {...props} input={{ title, tables }} />;
}
