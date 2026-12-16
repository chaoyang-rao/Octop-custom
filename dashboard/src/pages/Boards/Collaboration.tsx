import { Alert, App, Button, Drawer, Empty, Input, Spin } from "antd";
import { Plus, RefreshCw, Search, UsersRound } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  copyTemplate,
  listTemplates,
  publishTemplate,
  revokeTemplate,
} from "../../api/modules/boardShares";
import type {
  BoardTemplate,
  ShareInput,
  TemplateCopy,
  TemplateLibrary,
} from "../../api/types/boardShares";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import { parseApiError } from "../../utils/apiError";
import { installTemplate, unsubscribe } from "./boardSharing";
import CollaborationPublish, { TemplateCards } from "./CollaborationPublish";
import { metricLabel, useBoards } from "./model";
import type { Board } from "./types";
import styles from "./Collaboration.module.less";

const labels = "boards.sharing.";
type Draft = { board: Board; target?: BoardTemplate };

export default function Collaboration({
  board,
  initialCardId,
  onClose,
}: {
  board: Board;
  initialCardId?: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { message, modal } = App.useApp();
  const timeZone = useServerTimezone();
  const [state, save] = useBoards();
  const [local, setLocal] = useState(false);
  const [reload, setReload] = useState(0);
  const [library, setLibrary] = useState<TemplateLibrary>();
  const [failed, setFailed] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [search, setSearch] = useState("");
  const [draft, setDraft] = useState<Draft | undefined>(() => {
    if (!initialCardId) return;
    const card = board.cards.find((item) => item.id === initialCardId);
    if (!card) return;
    const title =
      card.title || card.metrics.map(metricLabel).join(" / ") || board.name;
    return { board: { ...board, name: title.slice(0, 60), cards: [card] } };
  });
  const [preview, setPreview] = useState<TemplateCopy>();
  const controller = useRef<AbortController>();

  useEffect(() => {
    const request = new AbortController();
    controller.current = request;
    setFailed(undefined);
    setLibrary(undefined);
    setSearch("");
    void listTemplates(local, request.signal)
      .then((result) => {
        if (!request.signal.aborted) setLibrary(result);
      })
      .catch((error: unknown) => {
        if (!request.signal.aborted)
          setFailed(parseApiError(error)?.message || "");
      });
    return () => request.abort();
  }, [local, reload]);

  const mode = library?.mode;
  const available = mode === "enterprise" || mode === "local";
  const subscriptions = state.boards.filter(
    (item) => item.subscription?.mode === mode,
  );
  const subscribed = (template: BoardTemplate) =>
    subscriptions.find((item) => item.subscription?.id === template.id);
  function audience(template: BoardTemplate) {
    if (template.audience === "all") return t(labels + "all");
    if (!template.mine) return t(labels + "selected");
    if (!template.member_ids.length) return t(labels + "private");
    return template.member_ids
      .map(
        (id) => library?.members.find((member) => member.id === id)?.name ?? id,
      )
      .join(" · ");
  }
  function detach(item: Board) {
    if (
      save({
        ...state,
        boards: state.boards.map((b) =>
          b.id === item.id ? unsubscribe(b) : b,
        ),
      })
    ) {
      message.success(t(labels + "detached"));
    }
  }
  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    try {
      await action();
    } catch (error) {
      if (error instanceof Error && error.name === "AbortError") return;
      const text = error instanceof Error ? error.message : "";
      if (text.startsWith("Request failed: 409"))
        message.warning(t(labels + "conflict"));
      else if (/^Request failed: (400|422)\b/.test(text))
        message.error(t(labels + "invalid"));
      else message.error(parseApiError(error)?.message || t(labels + "error"));
    } finally {
      setBusy(false);
    }
  }
  async function publish(input: ShareInput) {
    if (!available || !library || !draft) return;
    const { template, skipped } = await publishTemplate(
      mode,
      input,
      draft.target,
    );
    setLibrary({
      ...library,
      templates: [
        template,
        ...library.templates.filter((item) => item.id !== template.id),
      ],
    });
    setSearch("");
    setDraft(undefined);
    if (skipped) message.warning(t(labels + "skipped", { count: skipped }));
    else message.success(t(labels + "published"));
  }
  function revoke(template: BoardTemplate) {
    if (!available || !library) return;
    modal.confirm({
      title: t(labels + "confirmRevoke", { name: template.name }),
      content: t(labels + "revokeHint"),
      okText: t(labels + "revoke"),
      okButtonProps: { danger: true },
      cancelText: t("boards.page.cancel"),
      onOk: () =>
        run(async () => {
          await revokeTemplate(mode, template);
          setLibrary({
            ...library,
            templates: library.templates.filter(
              (item) => item.id !== template.id,
            ),
          });
          message.success(t(labels + "revoked"));
        }),
    });
  }
  async function inspect(template: BoardTemplate) {
    const signal = controller.current?.signal;
    if (!available || !signal) return;
    const result = await copyTemplate(mode, template, signal);
    if (!signal.aborted) setPreview(result);
  }
  function install(subscribe: boolean) {
    if (!preview || !available) return;
    const next = installTemplate(state, mode, preview, subscribe);
    if (!next) return message.error(t(labels + "invalid"));
    if (save(next)) {
      message.success(t(labels + "copied"));
      onClose();
    }
  }
  const current = preview && subscribed(preview.template);
  const updates =
    current?.subscription &&
    preview &&
    current.subscription.revision < preview.template.revision;
  const templates = library?.templates.filter((item) =>
    [item.name, item.owner, ...item.sources].some((field) =>
      field.toLowerCase().includes(search.trim().toLowerCase()),
    ),
  );
  return (
    <Drawer
      open
      title={
        <div className={styles.heading}>
          <UsersRound size={18} />
          {t(labels + "title")}
        </div>
      }
      width="min(490px,100vw)"
      onClose={onClose}
      styles={{ body: { padding: 16 } }}
      extra={
        (!draft || failed !== undefined) &&
        !preview && (
          <Button
            type="text"
            loading={busy}
            aria-label={t(labels + "reload")}
            icon={<RefreshCw size={15} />}
            onClick={() => setReload((r) => r + 1)}
          />
        )
      }
    >
      <div className={styles.stack}>
        {failed !== undefined && (
          <Alert
            type="error"
            showIcon
            message={failed || t(labels + "error")}
          />
        )}
        {failed === undefined && !library && <Spin />}
        {library && !available && (
          <>
            <Alert
              type="warning"
              showIcon
              message={t(labels + mode)}
              description={t(labels + "fallbackHint")}
            />
            <div className={styles.actions}>
              <Button onClick={() => setReload((r) => r + 1)}>
                {t("boards.page.retry")}
              </Button>
              <Button type="primary" onClick={() => setLocal(true)}>
                {t(labels + "fallback")}
              </Button>
            </div>
          </>
        )}
        {library && available && (
          <>
            <div className={styles.note}>
              <div className={styles.row}>
                <strong>{t(labels + (local ? "personal" : mode))}</strong>
                {local && !draft && !preview && (
                  <Button
                    type="link"
                    size="small"
                    disabled={busy}
                    onClick={() => setLocal(false)}
                  >
                    {t(labels + "reconnect")}
                  </Button>
                )}
              </div>
              {t(labels + "privacy")}
            </div>
            {draft ? (
              <CollaborationPublish
                {...draft}
                personal={local}
                members={library.members}
                busy={busy}
                onBack={() => setDraft(undefined)}
                onPublish={(input) => void run(() => publish(input))}
              />
            ) : preview ? (
              <>
                <div>
                  <strong>
                    {preview.template.name} · v{preview.template.revision}
                  </strong>
                  <div className={styles.meta}>
                    {t(labels + "included", { count: preview.cards.length })} ·{" "}
                    {t(
                      "boards.page." +
                        (preview.refreshMinutes ? "every" : "manual"),
                      { minutes: preview.refreshMinutes },
                    )}
                  </div>
                </div>
                {!!preview.missing_sources.length && (
                  <Alert
                    type="warning"
                    showIcon
                    message={t(labels + "missing", {
                      sources: preview.missing_sources.join(" · "),
                    })}
                  />
                )}
                {preview.cards.length ? (
                  <TemplateCards cards={preview.cards} />
                ) : (
                  <Alert type="warning" message={t(labels + "noAccess")} />
                )}
                <div className={styles.meta}>
                  {updates
                    ? t(labels + "syncHint", { name: current.name })
                    : !current && t(labels + "subscribeHint")}
                </div>
                <div className={styles.footer}>
                  <Button onClick={() => setPreview(undefined)}>
                    {t(labels + "back")}
                  </Button>
                  {preview.cards.length > 0 && (
                    <>
                      <Button onClick={() => install(false)}>
                        {t(labels + "copy")}
                      </Button>
                      {(!current || updates) && (
                        <Button type="primary" onClick={() => install(true)}>
                          {t(labels + (updates ? "sync" : "subscribe"))}
                        </Button>
                      )}
                    </>
                  )}
                </div>
              </>
            ) : (
              <>
                <div className={styles.row}>
                  <strong>{t(labels + "library")}</strong>
                  <Button
                    type="primary"
                    icon={<Plus size={15} />}
                    disabled={busy}
                    onClick={() => setDraft({ board })}
                  >
                    {t(labels + "new")}
                  </Button>
                </div>
                {library.templates.length > 0 && (
                  <Input
                    allowClear
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    prefix={<Search size={14} />}
                    aria-label={t(labels + "search")}
                    placeholder={t(labels + "search")}
                  />
                )}
                {!templates?.length && (
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={t(
                      labels + (search.trim() ? "noMatch" : "empty"),
                    )}
                  />
                )}
                <div>
                  {templates?.map((template) => {
                    const subscription = subscribed(template);
                    const newer =
                      subscription?.subscription &&
                      subscription.subscription.revision < template.revision;
                    return (
                      <section key={template.id} className={styles.item}>
                        <div className={styles.row}>
                          <strong>
                            {template.name} · v{template.revision}
                          </strong>
                          {subscription && (
                            <span className={styles.badge}>
                              {t(
                                labels + (newer ? "newVersion" : "subscribed"),
                              )}
                            </span>
                          )}
                        </div>
                        <div className={styles.meta}>
                          {template.mine ? t(labels + "mine") : template.owner}{" "}
                          ·{" "}
                          {t("boards.dynamic.cardCount", {
                            count: template.card_count,
                          })}{" "}
                          ·{" "}
                          {formatServerDateTime(template.updated_at, timeZone)}
                        </div>
                        <div className={styles.meta}>
                          {t(labels + "visibility")} · {audience(template)}
                        </div>
                        {template.sources.length > 0 && (
                          <div className={styles.meta}>
                            {template.sources.join(" · ")}
                          </div>
                        )}
                        <div className={styles.actions}>
                          <Button
                            size="small"
                            disabled={busy}
                            onClick={() => void run(() => inspect(template))}
                          >
                            {t(labels + (newer ? "viewUpdate" : "view"))}
                          </Button>
                          {subscription && (
                            <Button
                              size="small"
                              disabled={busy}
                              onClick={() => detach(subscription)}
                            >
                              {t(labels + "unsubscribe")}
                            </Button>
                          )}
                          {template.mine && (
                            <>
                              <Button
                                size="small"
                                disabled={busy}
                                onClick={() =>
                                  setDraft({ board, target: template })
                                }
                              >
                                {t(labels + "update")}
                              </Button>
                              <Button
                                size="small"
                                type="text"
                                danger
                                disabled={busy}
                                onClick={() => revoke(template)}
                              >
                                {t(labels + "revoke")}
                              </Button>
                            </>
                          )}
                        </div>
                      </section>
                    );
                  })}
                  {subscriptions
                    .filter(
                      (item) =>
                        !library.templates.some(
                          (template) => template.id === item.subscription?.id,
                        ),
                    )
                    .map((item) => (
                      <section className={styles.item} key={item.id}>
                        <strong>{item.name}</strong>
                        <div className={styles.meta}>
                          {t(labels + "inactive")}
                        </div>
                        <div className={styles.actions}>
                          <Button
                            disabled={busy}
                            size="small"
                            onClick={() => detach(item)}
                          >
                            {t(labels + "unsubscribe")}
                          </Button>
                        </div>
                      </section>
                    ))}
                </div>
              </>
            )}
          </>
        )}
      </div>
    </Drawer>
  );
}
