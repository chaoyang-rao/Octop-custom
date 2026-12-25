import { useRef, useState } from "react";
import {
  Button,
  Modal,
  Input,
  Empty,
  Space,
  Tag,
  Select,
  Typography,
  Alert,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  activityApi,
  type Ranking,
  type Hit,
} from "../../api/modules/activity";
import { message } from "../../utils/antdMessage";
import { apiErrorMessage } from "../../utils/apiError";

export default function HitTest({
  id,
  configure,
}: {
  id: string;
  configure: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [rows, setRows] = useState<Hit[]>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [ranking, setRanking] = useState<Ranking>();
  const [choice, setChoice] = useState(-1);
  const seq = useRef(0);
  async function show() {
    setOpen(true);
    if (!configure) return;
    try {
      const r = await activityApi.ranking();
      setRanking(r);
      setChoice(
        r.enabled
          ? r.options.findIndex(
              (p) => p.provider_id === r.provider_id && p.model === r.model,
            )
          : -1,
      );
    } catch (e) {
      setError(apiErrorMessage(e, t("runReview.error")));
    }
  }
  async function search() {
    if (!query.trim() || busy) return;
    const generation = ++seq.current;
    setRows(undefined);
    setError("");
    setBusy(true);
    try {
      const hits = await activityApi.test(id, query.trim());
      if (generation === seq.current) setRows(hits);
    } catch (e) {
      if (generation === seq.current)
        setError(apiErrorMessage(e, t("runReview.error")));
    } finally {
      if (generation === seq.current) setBusy(false);
    }
  }
  return (
    <>
      <Button size="small" onClick={show}>
        {t("runReview.search")}
      </Button>
      <Modal
        title={t("runReview.search")}
        open={open}
        footer={null}
        width={700}
        onCancel={() => {
          seq.current++;
          setBusy(false);
          setOpen(false);
        }}
      >
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            {t("runReview.kbNote")}
          </Typography.Text>
          <Input.Search
            value={query}
            disabled={busy}
            maxLength={1000}
            allowClear
            placeholder={t("runReview.question")}
            onChange={(e) => setQuery(e.target.value)}
            loading={busy}
            onSearch={search}
            enterButton={t("runReview.lookup")}
          />
          {error && <Alert type="error" message={error} />}
          {rows?.length === 0 && <Empty description={t("runReview.empty")} />}
          {rows?.map((hit, i) => (
            <section key={hit.document_id + "-" + hit.ordinal}>
              <Typography.Text strong>
                {i + 1}. {hit.filename} ·{" "}
                {t("runReview.hit", { n: hit.ordinal })}
              </Typography.Text>
              <div style={{ marginBlock: 6 }}>
                <Tag>
                  {t("runReview.keyword")} {hit.keyword_rank ?? "—"}
                </Tag>
                <Tag>
                  {t("runReview.vector")} {hit.vector_rank ?? "—"}
                </Tag>
                <Tag color="blue">
                  {t(hit.reranked ? "runReview.remote" : "runReview.rank")}{" "}
                  {hit.score.toFixed(4)}
                </Tag>
              </div>
              <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                {hit.matched}
              </div>
              {hit.matched !== hit.passage && (
                <details>
                  <summary>{t("runReview.parent")}</summary>
                  <p
                    style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
                  >
                    {hit.passage}
                  </p>
                </details>
              )}
            </section>
          ))}
          {ranking && (
            <details>
              <summary>{t("runReview.rerank")}</summary>
              <p>{t("runReview.rerankNote")}</p>
              <Space wrap>
                <Select
                  style={{ width: 310, maxWidth: "65vw" }}
                  value={choice}
                  onChange={setChoice}
                  options={[
                    { value: -1, label: t("runReview.local") },
                    ...ranking.options.map((r, i) => ({
                      value: i,
                      label: r.provider + " / " + r.model,
                    })),
                  ]}
                />
                <Button
                  onClick={async () => {
                    try {
                      await activityApi.setRanker(ranking.options[choice]);
                      setRows(undefined);
                      message.success(t("runReview.saved"));
                    } catch (e) {
                      setError(apiErrorMessage(e, t("runReview.error")));
                    }
                  }}
                >
                  {t("runReview.save")}
                </Button>
              </Space>
            </details>
          )}
        </Space>
      </Modal>
    </>
  );
}
