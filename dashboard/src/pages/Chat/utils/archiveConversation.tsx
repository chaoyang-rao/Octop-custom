import type { MenuProps } from "antd";
import type { TFunction } from "i18next";
import { conversationsApi } from "../../../api/modules/conversations";
import { Archive } from "../../../components/arcIcons";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { emitSessionEvent } from "../hooks/chatStore";

/** Archive in small batches so one failed conversation can be retried on its own. */
export async function archiveConversations(threadIds: readonly string[]) {
  const archivedIds = new Set<string>();
  const errors: unknown[] = [];
  for (let start = 0; start < threadIds.length; start += 4) {
    const batch = threadIds.slice(start, start + 4);
    const results = await Promise.allSettled(
      batch.map((id) => conversationsApi.archive(id, true)),
    );
    results.forEach((result, index) => {
      if (result.status === "rejected") {
        errors.push(result.reason);
        return;
      }
      const sessionId = batch[index];
      archivedIds.add(sessionId);
      emitSessionEvent({
        kind: "sessionArchived",
        sessionId,
        agentId: result.value.agent_id,
      });
    });
  }
  return { archivedIds, errors };
}

export function archiveConversationMenuItem(
  threadId: string,
  t: TFunction,
): NonNullable<MenuProps["items"]>[number] {
  return {
    key: "archive",
    label: t("conversationLibrary.archive"),
    icon: <Archive size={14} aria-hidden />,
    onClick: async ({ domEvent }) => {
      domEvent.stopPropagation();
      try {
        const archived = await conversationsApi.archive(threadId, true);
        emitSessionEvent({
          kind: "sessionArchived",
          sessionId: threadId,
          agentId: archived.agent_id,
        });
        message.success(t("conversationLibrary.archived"));
      } catch (error) {
        message.error(
          apiErrorMessage(error, t("conversationLibrary.actionFailed"), t),
        );
      }
    },
  };
}
