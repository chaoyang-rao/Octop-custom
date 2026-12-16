import {
  Alert,
  Button,
  Input,
  Modal,
  Segmented,
  Tooltip,
  type InputRef,
} from "antd";
import { ChevronUp } from "lucide-react";
import { PromptIcon } from "./boardIcons";
import { useEffect, useRef, useState, type RefObject } from "react";
import { useTranslation } from "react-i18next";
import { useLocation, useNavigate } from "react-router-dom";
import {
  wantsBoardMonitor,
  wantsCodeWidget,
  wantsCodePage,
} from "../Chat/utils/boardEdit";
import { parseApiError } from "../../utils/apiError";
import {
  metricLabel,
  parseMetrics,
  planBoard,
  quickBoard,
  type Proposal,
} from "./model";
import { cardTitle } from "./BoardData";
import DynamicData from "./DynamicData";
import styles from "./index.module.less";

const labels = "boards.page.";
const custom = "boards.dynamic.";

export default function BoardPrompt({
  onAccept,
  onBusy,
  editMode,
  onEditMode,
  onEdit,
  onMonitor,
  onCode,
  onPage,
  onCollapse,
  input,
  timeZone,
}: {
  onAccept: (proposal: Proposal, append: boolean) => boolean;
  onBusy: (busy: boolean) => void;
  editMode: boolean;
  onEditMode: (enabled: boolean) => void;
  onEdit: (prompt: string) => void;
  onMonitor: (prompt?: string) => void;
  onCode: (prompt: string) => void;
  onPage: (prompt: string) => void;
  onCollapse?: () => void;
  input: RefObject<InputRef>;
  timeZone: string;
}) {
  const { t } = useTranslation();
  const location = useLocation();
  const navigate = useNavigate();
  const [prompt, setPrompt] = useState("");
  const monitoring = wantsBoardMonitor(prompt, true);
  const [proposal, setProposal] = useState<Proposal>();
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<{
    message: string;
    canFallback: boolean;
  }>();
  const running = useRef<AbortController>();
  function prefill(text: string) {
    setPrompt(text);
    setNotice(undefined);
    input.current?.focus();
  }
  useEffect(() => {
    const value = location.state?.boardPrompt;
    if (typeof value === "string" && value.trim()) {
      onEditMode(false);
      setPrompt(value.trim().slice(0, 1200));
      input.current?.focus();
      navigate(location.pathname, { replace: true, state: null });
    }
  }, [input, location.pathname, location.state, navigate, onEditMode]);
  function cancel() {
    running.current?.abort();
    setLoading(false);
  }
  const busy = loading || !!proposal;
  useEffect(() => {
    onBusy(busy);
  }, [busy, onBusy]);
  useEffect(() => () => running.current?.abort(), []);
  const preview = async () => {
    if (loading || !prompt.trim()) return;
    const controller = new AbortController();
    running.current = controller;
    setLoading(true);
    setNotice(undefined);
    try {
      const result = await planBoard(prompt.trim(), controller.signal);
      if (controller.signal.aborted) return;
      if (result.cards.length) setProposal(result);
      else
        setNotice({
          message: result.warnings.join(" ") || t(custom + "unmatched"),
          canFallback: false,
        });
    } catch (error) {
      if (!controller.signal.aborted)
        setNotice({
          message: parseApiError(error)?.message || t(custom + "failed"),
          canFallback: parseMetrics(prompt).length > 0,
        });
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  };
  function accept(append: boolean) {
    if (!proposal || !onAccept(proposal, append)) return;
    setProposal(undefined);
    setNotice(undefined);
    setPrompt("");
  }
  const live = !!proposal?.previews.length;
  return (
    <div className={styles.promptShell}>
      <div className={styles.promptLine}>
        <Segmented
          disabled={loading}
          value={editMode ? "edit" : "new"}
          options={[
            { value: "new", label: t("boards.edit.new") },
            { value: "edit", label: t("boards.edit.current") },
          ]}
          onChange={(value) => {
            onEditMode(value === "edit");
            setNotice(undefined);
            input.current?.focus();
          }}
        />
        <form
          className={styles.prompt}
          onSubmit={(e) => {
            e.preventDefault();
            if (monitoring) {
              onMonitor(prompt.trim());
              setPrompt("");
            } else if (wantsCodePage("工作台 " + prompt.trim())) {
              onPage(prompt.trim());
              setPrompt("");
            } else if (
              !editMode &&
              wantsCodeWidget("工作台 " + prompt.trim())
            ) {
              onCode(prompt.trim());
              setPrompt("");
            } else if (editMode) {
              onEdit(prompt.trim());
              setPrompt("");
            } else void preview();
          }}
        >
          <PromptIcon size={17} />
          <Input
            ref={input}
            aria-label={t(labels + "prompt")}
            value={prompt}
            maxLength={1200}
            allowClear
            disabled={loading}
            placeholder={t(
              editMode ? "boards.edit.placeholder" : custom + "placeholder",
            )}
            variant="borderless"
            onChange={(e) => {
              setPrompt(e.target.value);
              setNotice(undefined);
            }}
          />
          <Button
            htmlType="submit"
            type="text"
            disabled={!editMode && !prompt.trim()}
            loading={loading}
          >
            {t(
              monitoring
                ? "boards.monitorChat.entry"
                : editMode
                ? "boards.edit.action"
                : labels + "generate",
            )}
          </Button>
        </form>
        {onCollapse && (
          <Tooltip title={t(labels + "hidePrompt")}>
            <Button
              type="text"
              className={styles.promptCollapseBtn}
              aria-label={t(labels + "hidePrompt")}
              icon={<ChevronUp size={16} />}
              disabled={loading}
              onClick={onCollapse}
            />
          </Tooltip>
        )}
      </div>
      <div className={styles.promptHelp} role="status">
        {loading ? (
          <>
            <span>{t(custom + "loading")}</span>
            <Button type="text" size="small" onClick={cancel}>
              {t(labels + "cancel")}
            </Button>
          </>
        ) : (
          <>
            <span>{t(custom + "examples")}</span>
            {(editMode
              ? ["move", "chart", "query"]
              : ["inspection", "profit"]
            ).map((id) => (
              <Button
                className={styles.promptChip}
                type="text"
                size="small"
                key={id}
                onClick={() =>
                  prefill(
                    t((editMode ? "boards.edit." : custom) + id + "Prompt"),
                  )
                }
              >
                {t((editMode ? "boards.edit." : custom) + id)}
              </Button>
            ))}
            <Button
              className={styles.promptChip}
              type="text"
              size="small"
              onClick={() => onMonitor()}
            >
              {t("boards.monitorChat.quick")}
            </Button>
          </>
        )}
      </div>
      {notice && (
        <Alert
          type="warning"
          showIcon
          message={notice.message}
          action={
            notice.canFallback && (
              <Button
                size="small"
                onClick={() => setProposal(quickBoard(prompt.trim()))}
              >
                {t(custom + "quick")}
              </Button>
            )
          }
        />
      )}
      {proposal && (
        <Modal
          open
          width={680}
          title={
            <>
              <span>{t(labels + "preview")}</span> ·{" "}
              <span>
                {t(custom + "cardCount", { count: proposal.cards.length })}
              </span>
            </>
          }
          onCancel={() => setProposal(undefined)}
          footer={
            <div className={styles.previewActions}>
              <Button onClick={() => setProposal(undefined)}>
                {t(labels + "cancel")}
              </Button>
              <Button onClick={() => accept(true)}>
                {t(labels + "append")}
              </Button>
              <Button
                type="primary"
                disabled={!proposal.name.trim()}
                onClick={() => accept(false)}
              >
                {t(labels + "create")}
              </Button>
            </div>
          }
        >
          <div className={styles.preview}>
            {live ? (
              <span>{t(custom + "live")}</span>
            ) : (
              <Alert
                type="warning"
                message={t(custom + "quickHint")}
                showIcon
              />
            )}
            {proposal.warnings.length > 0 && (
              <Alert
                type="warning"
                message={proposal.warnings.join(" ")}
                showIcon
              />
            )}
            <div className={styles.actions}>
              <Input
                aria-label={t(labels + "name")}
                value={proposal.name}
                maxLength={60}
                onChange={(e) =>
                  setProposal({ ...proposal, name: e.target.value })
                }
              />
              <span>
                {t(labels + (proposal.refreshMinutes ? "every" : "manual"), {
                  minutes: proposal.refreshMinutes,
                })}
              </span>
            </div>
            {proposal.cards.map((card, i) => (
              <div className={styles.previewItem} key={card.id}>
                <span>{t(labels + card.type)}</span>
                <div>
                  <strong>{cardTitle(card, t(labels + card.type))}</strong>
                  {live ? (
                    <DynamicData
                      type={card.type}
                      timeZone={timeZone}
                      data={proposal.previews[i]}
                      onExpanded={(next) =>
                        setProposal(
                          (prev) =>
                            prev && {
                              ...prev,
                              previews: prev.previews.map((item, j) =>
                                i === j ? next : item,
                              ),
                              cards: prev.cards.map((item, j) =>
                                i === j
                                  ? { ...item, recipe: next.recipe }
                                  : item,
                              ),
                            },
                        )
                      }
                    />
                  ) : (
                    card.metrics.length > 1 && (
                      <div>{card.metrics.map(metricLabel).join(" / ")}</div>
                    )
                  )}
                </div>
              </div>
            ))}
            {!live && <span>{t(labels + "periodHint")}</span>}
          </div>
        </Modal>
      )}
    </div>
  );
}
