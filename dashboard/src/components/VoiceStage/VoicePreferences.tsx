import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Play, Square, Search, X } from "lucide-react";
import {
  domainTerms,
  parseTerms,
  preferences,
  savePreferences,
} from "./preferences";
import {
  cloudSettings,
  supportsQwen,
  previewQwen,
  type CloudSettings,
} from "./qwen";
import { qwenVoices } from "./qwenVoices";
import {
  SpeakerEnrollSession,
  deleteSpeaker,
  setSpeakerEnabled,
  speakerStatus,
  supportsSpeakerId,
  type SpeakerStatus,
} from "./speaker";
import "./VoicePreferences.css";

function normalizeVoice(value: string) {
  return value
    .normalize("NFD")
    .toLowerCase()
    .replace(/[\p{M}\s·-]/gu, "");
}
const voiceIndex = qwenVoices.map(([id, name]) => ({
  id,
  name,
  search: normalizeVoice(name + " " + id),
  unique: qwenVoices.filter(([, label]) => label === name).length === 1,
}));

export type Preview = (
  text: string,
  finish: (ok: boolean) => void,
) => () => void;

type Props = {
  owner: number;
  preview: Preview;
  english?: boolean;
};

const ENROLL_PROMPTS = [
  "你好小通，帮我看看今天的订单情况",
  "我想核对一下东莞仓的质检通过率",
  "如果发现异常数据，先跟我说结论",
];

function SpeakerSection({
  owner,
  english,
}: {
  owner: number;
  english?: boolean;
}) {
  const tr = (zh: string, en: string) => (english ? en : zh);
  const [status, setStatus] = useState<SpeakerStatus>();
  const [enrolling, setEnrolling] = useState(false);
  const [clipStep, setClipStep] = useState(0);
  const [recording, setRecording] = useState(false);
  const [level, setLevel] = useState(0);
  const [duration, setDuration] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [err, setErr] = useState("");
  const session = useRef<SpeakerEnrollSession | null>(null);
  const pollTimer = useRef<number | undefined>(undefined);
  const mounted = useRef(true);

  const stopPolling = useCallback(() => {
    window.clearInterval(pollTimer.current);
    pollTimer.current = undefined;
  }, []);

  const cancelEnroll = useCallback(() => {
    stopPolling();
    session.current?.cancel();
    session.current = null;
    if (mounted.current) {
      setEnrolling(false);
      setRecording(false);
      setLevel(0);
      setDuration(0);
    }
  }, [stopPolling]);

  const refresh = useCallback(async () => {
    try {
      const next = await speakerStatus(owner);
      if (mounted.current) setStatus(next);
    } catch {
      if (mounted.current)
        setErr(tr("无法读取声纹状态。", "Unable to read voiceprint status."));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owner, english]);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const onVisibility = () => {
      if (document.hidden) cancelEnroll();
      else void refresh();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      mounted.current = false;
      document.removeEventListener("visibilitychange", onVisibility);
      cancelEnroll();
    };
  }, [cancelEnroll, refresh]);

  const beginPolling = useCallback(
    (active: SpeakerEnrollSession) => {
      stopPolling();
      pollTimer.current = window.setInterval(() => {
        void active
          .poll()
          .then((snap) => {
            if (!mounted.current || session.current !== active) return;
            setRecording(snap.recording);
            setLevel(snap.level);
            setDuration(snap.duration);
          })
          .catch(() => {});
      }, 120);
    },
    [stopPolling],
  );

  const enrollErrorText = (code?: string) => {
    switch (code) {
      case "too_short":
        return tr(
          "有效人声太短，请完整朗读这一句（至少 1.2 秒）。",
          "Too short. Please read the full sentence (at least 1.2s).",
        );
      case "inconsistent":
        return tr(
          "和前一句声纹差异较大，请由本人在安静环境重试。",
          "Voice differed from the previous clip. Please try again.",
        );
      case "mic_denied":
        return tr(
          "请在系统设置中允许使用麦克风后再录入。",
          "Allow microphone access in System Settings.",
        );
      default:
        return tr("录入失败，请重试。", "Enrollment failed. Please retry.");
    }
  };

  async function startEnroll(isNext = false) {
    setErr("");
    setNotice("");
    setBusy(true);
    try {
      let active = session.current;
      if (!isNext || !active) {
        cancelEnroll();
        active = new SpeakerEnrollSession(owner);
        session.current = active;
        setEnrolling(true);
        setClipStep(0);
        await active.start();
      } else {
        await active.next();
      }
      if (!mounted.current || session.current !== active) return;
      setRecording(true);
      setDuration(0);
      setLevel(0);
      beginPolling(active);
    } catch (e) {
      const code = e instanceof Error ? e.message : String(e);
      cancelEnroll();
      if (mounted.current) setErr(enrollErrorText(code));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  async function finishCurrentClip() {
    const active = session.current;
    if (!active || busy) return;
    stopPolling();
    setRecording(false);
    setLevel(0);
    setBusy(true);
    setErr("");
    try {
      const res = await active.finishClip();
      if (!mounted.current || session.current !== active) return;
      if (!res.ok) {
        setErr(enrollErrorText(res.error));
        return;
      }
      const count = res.count ?? 0;
      const target = res.target ?? ENROLL_PROMPTS.length;
      if (res.completed) {
        session.current = null;
        setEnrolling(false);
        setClipStep(0);
        setDuration(0);
        setNotice(
          tr(
            "录入完成，已开启「只听我的声音」（Octop 与哆啦共用）。",
            "Enrolled and enabled for both Octop and Dora.",
          ),
        );
        await refresh();
      } else {
        setClipStep(count);
        setDuration(0);
        setNotice(
          tr(
            `已录入 ${count}/${target} 句，请继续下一句。`,
            `Captured ${count}/${target}. Record the next sentence.`,
          ),
        );
      }
    } catch (e) {
      const code = e instanceof Error ? e.message : String(e);
      if (mounted.current) setErr(enrollErrorText(code));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  async function toggleEnabled() {
    if (!status?.enrolled || busy) return;
    setBusy(true);
    setErr("");
    setNotice("");
    try {
      const next = await setSpeakerEnabled(owner, !status.enabled);
      if (mounted.current) {
        setStatus(next);
        setNotice(
          next.enabled
            ? tr("已开启「只听我的声音」。", "Voiceprint filter enabled.")
            : tr("已关闭声纹过滤。", "Voiceprint filter turned off."),
        );
      }
    } catch {
      if (mounted.current)
        setErr(tr("切换失败，请重试。", "Failed to update setting."));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  async function removeProfile() {
    if (busy) return;
    cancelEnroll();
    setBusy(true);
    setErr("");
    setNotice("");
    try {
      const next = await deleteSpeaker(owner);
      if (mounted.current) {
        setStatus(next);
        setNotice(tr("已删除本机声纹。", "Local voiceprint deleted."));
      }
    } catch {
      if (mounted.current)
        setErr(tr("删除失败，请重试。", "Failed to delete voiceprint."));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  if (!supportsSpeakerId()) return null;
  const available = status?.available !== false;
  const enrolled = !!status?.enrolled;
  const enabled = !!status?.enabled;
  const prompt = ENROLL_PROMPTS[Math.min(clipStep, ENROLL_PROMPTS.length - 1)];

  return (
    <div className="vo-speaker" aria-label={tr("声纹识别", "Voiceprint")}>
      <div className="vo-heading">
        <strong>{tr("只听我的声音", "Only listen to me")}</strong>
        <button
          type="button"
          className="vo-switch"
          role="switch"
          aria-checked={enabled}
          aria-label={tr("只听我的声音", "Only listen to me")}
          disabled={busy || !enrolled || !available || enrolling}
          onClick={() => void toggleEnabled()}
        >
          <span>{enabled ? tr("已开启", "On") : tr("已关闭", "Off")}</span>
        </button>
      </div>
      <p>
        {!available
          ? tr("本机声纹模型未就绪。", "Local voiceprint model unavailable.")
          : enrolled
          ? enabled
            ? tr(
                "已启用本机声纹过滤（Octop 与哆啦共用），过滤他人发言。",
                "Local voiceprint filter is active for both Octop and Dora.",
              )
            : tr(
                "已录入声纹（Octop 与哆啦共用），当前未开启过滤。",
                "Voiceprint saved locally (shared). Filter is currently off.",
              )
          : tr(
              "使用开源 3D-Speaker CAM++ 在本机录入 3 句短语，减少周围人声干扰。",
              "Enroll 3 short phrases locally with open-source 3D-Speaker CAM++.",
            )}
      </p>
      {enrolling ? (
        <div className="vo-enroll">
          <p className="vo-prompt">
            {tr(
              `第 ${clipStep + 1}/${
                ENROLL_PROMPTS.length
              } 句：请朗读「${prompt}」`,
              `Clip ${clipStep + 1}/${ENROLL_PROMPTS.length}: "${prompt}"`,
            )}
          </p>
          {recording && (
            <div className="vo-meter" aria-hidden="true">
              <div style={{ width: `${Math.round(level * 100)}%` }} />
            </div>
          )}
          <div className="vo-speaker-actions">
            {recording ? (
              <button
                type="button"
                className="vo-primary"
                disabled={busy || duration < 0.8}
                onClick={() => void finishCurrentClip()}
              >
                {tr(
                  `完成这句 (${duration.toFixed(1)}s)`,
                  `Done (${duration.toFixed(1)}s)`,
                )}
              </button>
            ) : (
              <button
                type="button"
                className="vo-primary"
                disabled={busy}
                onClick={() => void startEnroll(true)}
              >
                {clipStep === 0
                  ? tr("重试这一句", "Retry clip")
                  : tr("录下一句", "Record next")}
              </button>
            )}
            <button
              type="button"
              className="vo-link"
              disabled={busy}
              onClick={cancelEnroll}
            >
              {tr("取消", "Cancel")}
            </button>
          </div>
        </div>
      ) : (
        <div className="vo-speaker-actions">
          <button
            type="button"
            className="vo-primary"
            disabled={busy || !available}
            onClick={() => void startEnroll(false)}
          >
            {enrolled
              ? tr("重新录入", "Re-enroll")
              : tr("录入声纹", "Enroll voice")}
          </button>
          {enrolled && (
            <button
              type="button"
              className="vo-link"
              disabled={busy}
              onClick={() => void removeProfile()}
            >
              {tr("删除声纹", "Delete")}
            </button>
          )}
        </div>
      )}
      {notice && <p role="status">{notice}</p>}
      {err && <p role="alert">{err}</p>}
      <p>
        {tr(
          "声纹特征仅保存在本机，不上传云端、不保存录音；多人同时说话时仍可能受影响。",
          "Only local embeddings are saved; no audio is uploaded. Overlapping speech may still pass.",
        )}
      </p>
    </div>
  );
}

export function VoicePreferences(props: Props) {
  if (!props.owner || !supportsQwen()) return null;
  return <AccountVoice key={props.owner} {...props} />;
}

function AccountVoice({ owner, preview, english }: Props) {
  const [draft, setDraft] = useState(() => preferences(owner));
  const [cloud, setCloud] = useState<CloudSettings>();
  const [filter, setFilter] = useState("");
  const searchBox = useRef<HTMLInputElement>(null);
  const current = voiceIndex.find((v) => v.id === cloud?.voice);
  const keyword = normalizeVoice(filter);
  const matching = voiceIndex.filter((v) => v.search.includes(keyword));
  const [playing, setPlaying] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");
  const [localSaved, setLocalSaved] = useState<boolean | null>(null);
  const cancel = useRef<(() => void) | null>(null);
  const generation = useRef(0);
  const tr = (zh: string, en: string) => (english ? en : zh);
  const stop = useCallback(() => {
    generation.current++;
    cancel.current?.();
    cancel.current = null;
    setPlaying(null);
  }, []);
  const unavailable = tr(
    "无法读取授权，请检查钥匙串权限。",
    "Check Keychain access.",
  );
  const changing = useRef(false);
  const sync = useCallback(
    async (op: "status" | "configure" | "select", id?: string) => {
      if (changing.current) return;
      stop();
      const epoch = generation.current;
      changing.current = true;
      setBusy(true);
      setError("");
      setSaved("");
      try {
        const next = await cloudSettings(owner, op, id);
        if (generation.current !== epoch) return;
        setCloud(next);
        if (op === "select") {
          if (next.voice !== id) throw new Error("voice");
          setSaved(english ? "Saved for both apps" : "已保存，下一次通话生效");
        }
      } catch {
        if (generation.current === epoch)
          setError(
            op === "select"
              ? english
                ? "Voice was not changed. Check Keychain access and try again."
                : "音色未切换，请检查钥匙串权限后重试。"
              : unavailable,
          );
      } finally {
        if (generation.current === epoch) {
          changing.current = false;
          setBusy(false);
        }
      }
    },
    [english, owner, stop, unavailable],
  );
  useEffect(() => {
    void sync("status");
    const visibility = () => {
      if (document.hidden) {
        if (cancel.current) stop();
      } else void sync("status");
    };
    const refresh = () => {
      if (cancel.current === null) void sync("status");
    };
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("focus", refresh);
    return () => {
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("focus", refresh);
      changing.current = false;
      stop();
    };
  }, [stop, sync]);
  const atLimit = !!cloud && (cloud.spent < 0 || cloud.spent >= 30);
  const invalid = draft.engine === "business" && !parseTerms(draft.terms);
  function listen(id: string) {
    stop();
    if (playing === id) return;
    const epoch = generation.current;
    setPlaying(id);
    setError("");
    setSaved("");
    let finished = false;
    const finish = (reason?: string) => {
      if (generation.current !== epoch || finished) return;
      finished = true;
      cancel.current = null;
      setPlaying(null);
      if (reason) {
        const errors: Record<string, string> = {
          budget: tr(
            "请核对本月用量或使用小通本地朗读。",
            "Check usage or switch to local speech.",
          ),
          no_audio: tr(
            "千问没有返回试听音频，请重试。",
            "No sample audio was returned. Try again.",
          ),
          playback: tr(
            "无法播放，请检查声音输出设备。",
            "Check your audio output device.",
          ),
          local: tr(
            "无法启动小通朗读，请检查本地语音组件。",
            "Check the local voice component.",
          ),
        };
        setError(
          errors[reason] ??
            tr(
              "连接千问失败，请检查网络与百炼授权。",
              "Check your connection and Alibaba Cloud access.",
            ),
        );
      }
      if (id)
        void cloudSettings(owner)
          .then((next) => {
            if (generation.current === epoch) setCloud(next);
          })
          .catch(() => {});
    };
    try {
      const release = id
        ? previewQwen(owner, id, finish)
        : preview(
            "你好，我是小通。我们先看东莞仓的质检通过率，再核对负利润订单。",
            (ok) => finish(ok ? undefined : "local"),
          );
      if (!finished && generation.current === epoch) cancel.current = release;
    } catch {
      finish("playback");
    }
  }
  function changeFilter(value: string) {
    if (cancel.current) stop();
    setFilter(value);
  }
  function choice(id: string, name: string, subtitle: string, unique = true) {
    const accessible = unique ? name : name + " · " + subtitle;
    const active = id === (cloud?.voice ?? "");
    const live = playing === id;
    const action = live
      ? tr("停止试听", "Stop preview")
      : tr("试听", "Preview");
    return (
      <div key={id} className="vo-choice" data-selected={active}>
        <button
          type="button"
          className="vo-pick"
          disabled={busy || !cloud?.configured}
          aria-pressed={active}
          aria-label={accessible}
          title={name + " · " + subtitle}
          onClick={() => {
            if (!active) void sync("select", id);
          }}
        >
          <span className="vo-symbol">
            {active && <Check size={12} strokeWidth={3} />}
          </span>
          <span>
            <b>{name}</b>
            <small>{subtitle}</small>
          </span>
        </button>
        <button
          type="button"
          className="vo-preview"
          title={action}
          aria-label={action + " " + accessible}
          disabled={busy || (!!id && atLimit)}
          data-active={live}
          onClick={() => listen(id)}
        >
          {live ? <Square size={12} fill="currentColor" /> : <Play size={14} />}
        </button>
      </div>
    );
  }
  return (
    <section
      className="voice-options"
      aria-label={tr("语音设置", "Voice settings")}
    >
      <div className="vo-heading">
        <strong>{tr("千问实时语音", "Qwen Realtime")}</strong>
        <button
          type="button"
          className="vo-link"
          disabled={busy}
          onClick={() => void sync("configure")}
        >
          {cloud?.configured
            ? tr("管理授权", "Manage access")
            : tr("连接百炼", "Connect")}
        </button>
      </div>
      <p className="vo-status" role="status">
        {busy
          ? tr("正在同步…", "Syncing…")
          : saved ||
            (cloud?.configured
              ? tr(
                  "点选即保存，Octop 与哆啦共用。",
                  "Pick a voice for both Octop and Dora.",
                )
              : tr(
                  "连接北京地域的百炼业务空间即可使用。",
                  "Connect your Beijing workspace.",
                ))}
      </p>
      {cloud?.configured && (
        <>
          <div className="vo-find">
            <Search size={15} aria-hidden="true" />
            <input
              type="search"
              ref={searchBox}
              aria-label={tr("搜索音色", "Search voices")}
              placeholder={tr("搜索中文名或英文名", "Search by name")}
              value={filter}
              onChange={(e) => changeFilter(e.target.value)}
            />
            {filter && (
              <button
                type="button"
                onClick={() => {
                  changeFilter("");
                  searchBox.current?.focus();
                }}
                aria-label={tr("清除搜索", "Clear search")}
              >
                <X size={14} />
              </button>
            )}
            <span>
              {matching.length} / {voiceIndex.length}
            </span>
          </div>
          <p className="vo-current">
            {tr("当前音色", "Selected")} ·{" "}
            <strong>
              {current
                ? english
                  ? current.id
                  : current.name + " · " + current.id
                : cloud.voice || tr("小通", "Xiaotong")}
            </strong>
          </p>
          {matching.length ? (
            <div
              className="vo-list"
              key={keyword}
              role="group"
              aria-label={tr("千问音色", "Qwen voices")}
            >
              {matching.map(({ id, name, unique }) =>
                choice(
                  id,
                  english ? id : name,
                  english ? name : id,
                  english || unique,
                ),
              )}
            </div>
          ) : (
            <p>{tr("没有匹配的音色", "No matching voices")}</p>
          )}
        </>
      )}
      {error && <p role="alert">{error}</p>}
      {cloud?.configured && (
        <>
          <div className="vo-usage">
            <span>
              {cloud.spent < 0
                ? tr("用量暂不可读", "Usage unavailable")
                : tr("本月预估 ¥", "Monthly estimate ¥") +
                  cloud.spent.toFixed(2) +
                  " / ¥30"}
            </span>
            <span>
              {tr("通话与试听按量计费", "Calls and previews are billed")}
            </span>
          </div>
          {atLimit && (
            <p role="alert">
              {tr(
                "本月估算达到上限或用量不可读，请使用小通本地朗读。",
                "Usage limit reached or unavailable. Switch to local speech.",
              )}
            </p>
          )}
          <p>
            {tr(
              "打开语音页即可直接对话，周围的人声也可能被识别。空闲两分钟后转为本地待机。通话音频、续聊文字、业务词和答复摘录会发往百炼。",
              "While voice chat is open, nearby speech may be picked up. Listening returns to local after two idle minutes. Call audio, follow-up text, vocabulary and short replies go to Alibaba Cloud.",
            )}
          </p>
        </>
      )}
      <div className="vo-local">
        {choice(
          "",
          tr("小通", "Xiaotong"),
          tr("仅用本地语音", "Local voice only"),
        )}
        <p>
          {tr(
            "本地朗读固定使用小通。",
            "Local read-aloud always uses Xiaotong.",
          )}
        </p>
      </div>
      <SpeakerSection owner={owner} english={english} />
      <details className="vo-dictation">
        <summary>
          <span>{tr("转写与业务词", "Transcription and vocabulary")}</span>
          <ChevronDown size={15} />
        </summary>
        <div
          className="vo-modes"
          role="group"
          aria-label={tr("转写模式", "Recognition mode")}
        >
          {(["business", "general", "legacy"] as const).map((engine, i) => (
            <button
              type="button"
              key={engine}
              aria-pressed={draft.engine === engine}
              onClick={() => {
                setLocalSaved(null);
                setDraft({ ...draft, engine });
              }}
            >
              {
                (english
                  ? ["Business", "General", "Original"]
                  : ["业务增强", "通用", "原版"])[i]
              }
            </button>
          ))}
        </div>
        {draft.engine === "business" && (
          <>
            <details>
              <summary>{tr("查看内置词表", "Built-in terms")}</summary>
              <p>{domainTerms.join("、")}</p>
            </details>
            <label>
              {tr("我的业务词", "My vocabulary")}
              <textarea
                rows={3}
                maxLength={2000}
                value={draft.terms}
                placeholder={"北坡配件\n质推率=质退率"}
                onChange={(e) => {
                  setLocalSaved(null);
                  setDraft({ ...draft, terms: e.target.value });
                }}
              />
            </label>
            <p>
              {tr(
                "每行一个词，最多 60 个。固定误听可写成「质推率=质退率」。",
                "Enter up to 60 terms, one per line. Use 质推率=质退率 for a correction.",
              )}
            </p>
            {invalid && (
              <p role="alert">
                {tr(
                  "请用 2 至 40 个汉字或字母，纠错规则请避开数字和重复写法。",
                  "Use 2–40 letters or Han characters. Avoid numbers and duplicate corrections.",
                )}
              </p>
            )}
          </>
        )}
        <div className="vo-save">
          <p role={localSaved === false ? "alert" : "status"}>
            {localSaved === null
              ? tr("仅保存到当前应用", "This app only")
              : localSaved
              ? tr("转写设置已保存", "Saved")
              : tr("无法保存本地设置", "Local save failed")}
          </p>
          <button
            type="button"
            disabled={invalid}
            onClick={() => {
              try {
                savePreferences(owner, draft);
                setLocalSaved(true);
              } catch {
                setLocalSaved(false);
              }
            }}
          >
            {tr("保存转写设置", "Save transcription")}
          </button>
        </div>
      </details>
    </section>
  );
}
