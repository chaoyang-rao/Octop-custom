import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import {
  AudioLines,
  RotateCcw,
  Mic,
  MicOff,
  PhoneOff,
  Volume2,
  VolumeX,
} from "lucide-react";
import { QwenCall, cloudSettings, supportsQwen } from "./qwen";
import {
  SpeakerGateSession,
  pcm16Base64ToFloat32,
  supportsSpeakerId,
  type GateAction,
} from "./speaker";
import { VoiceContext } from "./voiceContext";
import { preferences, speechProfile } from "./preferences";
import { followUpMs, standby, wakeInput } from "./wake";

import { VoiceCaption } from "./VoiceCaption";
import { plainTextForSpeech } from "../../utils/plainTextForSpeech";
import { Particles } from "./Particles";
import type zh from "./zh.json";
import "./VoiceStage.css";

export type InputEvents = {
  onFinish?: (flush: () => Promise<void>) => void;
  audio?: AudioContext;
  pcm?: (samples: Float32Array, rate: number) => void;
  text: (text: string, final: boolean) => void;
  level: (power: number) => void;
  error: (message?: string) => void;
  close: () => void;
};
export type InputSource = (
  signal: AbortSignal,
  events: InputEvents,
) => Promise<void>;
export type VoiceProps = {
  labels: typeof zh;
  realtime?: { owner: number; topics?: string[]; primary?: boolean };
  entryTitle?: string;
  replyId?: string;
  onRealtime?: (active: boolean) => void;
  source: InputSource;
  expert: string;
  disabled: boolean;
  blocked: boolean;
  speaking: boolean;
  reply?: string;
  onSend: (text: string) => void;
  onSpeak?: (text: string) => void;
  onStop: () => void;
  onChange: (enabled: boolean) => void;
  onSound?: (enabled: boolean) => void;
  readAloud?: boolean;
  thread?: string | null;
};
type Mode = "off" | "loading" | "on" | "paused" | "failed";

function connectionMessage(labels: typeof zh, limit: boolean, reason?: string) {
  if (limit || reason === "budget") return labels.budget;
  const messages = labels.connectionErrors;
  return reason && Object.prototype.hasOwnProperty.call(messages, reason)
    ? messages[reason as keyof typeof messages]
    : labels.cloudError;
}

export default function VoiceStage(props: VoiceProps) {
  const {
    labels: l,
    source,
    blocked,
    speaking,
    reply,
    disabled,
    onChange,
    thread,
  } = props;
  const [mode, setMode] = useState<Mode>("off");
  const [until, setUntil] = useState(0);

  const [error, setError] = useState("");
  const [retryAttempt, setRetryAttempt] = useState(0);
  const [speakerRejected, setSpeakerRejected] = useState(false);
  const [caption, setCaption] = useState<{
    speaker: "user" | "assistant";
    text: string;
  }>();
  const [sound, setSound] = useState(true);
  const audible = props.readAloud ?? sound;
  const audibleRef = useRef(audible);
  audibleRef.current = audible;
  const cloud = useRef<QwenCall | null>(null);
  const speakerGate = useRef<SpeakerGateSession | null>(null);
  const speakerAccepted = useRef(false);
  const speakerLastAcceptedAt = useRef(0);
  const speakerRejecting = useRef(false);
  const lastCloudFeedAt = useRef(0);
  const tailTimer = useRef<number | undefined>(undefined);
  const rejectHintTimer = useRef<number | undefined>(undefined);
  // One in-memory conversation can span several transports and local wake periods.
  const conversation = useRef<VoiceContext | null>(null);
  const [cloudPhase, setCloudPhase] = useState<
    "loading" | "thinking" | "speaking" | "listening" | "standby" | null
  >(null);
  const state = useRef(standby());
  const session = useRef<AbortController | null>(null);
  const voice = useRef(props);
  voice.current = props;
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const level = useRef(0);
  const echo = useRef(false);
  const waiting = useRef(false);
  // The initial thread can arrive after pause/retry has detached the transport.
  const bindingThread = useRef(false);
  const settle = useRef<number | undefined>(undefined);
  const scope = JSON.stringify([
    props.realtime?.owner,
    props.expert,
    !!props.realtime?.primary,
    props.realtime?.topics ?? [],
  ]);
  const prior = useRef({ blocked, speaking, thread, scope });
  const lastReply = useRef("");
  const dialog = useRef<HTMLDialogElement>(null);
  const open = mode !== "off";
  const release = useCallback((discardConversation = true) => {
    window.clearTimeout(settle.current);
    settle.current = undefined;
    window.clearTimeout(tailTimer.current);
    tailTimer.current = undefined;
    window.clearTimeout(rejectHintTimer.current);
    rejectHintTimer.current = undefined;
    speakerGate.current?.close();
    speakerGate.current = null;
    speakerAccepted.current = false;
    speakerLastAcceptedAt.current = 0;
    speakerRejecting.current = false;
    lastCloudFeedAt.current = 0;
    setSpeakerRejected(false);
    const call = cloud.current;
    cloud.current = null;
    call?.close();
    if (discardConversation) {
      bindingThread.current = false;
      conversation.current?.clear();
      conversation.current = null;
    }
    setRetryAttempt(0);
    voice.current.onRealtime?.(false);
    setCloudPhase(null);
    setCaption(undefined);
    session.current?.abort();
    session.current = null;
    level.current = 0;
    state.current = standby();
    echo.current = false;
    waiting.current = false;
  }, []);
  const end = useCallback(
    (next: Mode = "off") => {
      release(next === "off");
      voice.current.onStop();
      setUntil(0);
      setMode(next);
      if (next === "off") onChange(false);
    },
    [release, onChange],
  );
  function sendToExpert(p: VoiceProps, text: string) {
    lastReply.current = p.replyId ?? p.reply ?? "";
    waiting.current = true;
    bindingThread.current = !p.thread;
    p.onSend(text);
  }
  function hear(raw: string, final: boolean) {
    const p = voice.current;
    if (p.disabled || p.blocked || document.hidden || modeRef.current !== "on")
      return;
    if (p.speaking && !final && raw) echo.current = true;
    const tail = echo.current && !p.speaking && !state.current.interrupting;
    if (final) echo.current = false;
    if (tail) return;
    const now = Date.now();
    const result = wakeInput(state.current, raw, final, p.speaking, now);
    if (result.stop) {
      p.onStop();
      setCaption(undefined);
    }
    if (result.question || (!p.speaking && !final && raw)) {
      setCaption({ speaker: "user", text: result.question || raw });
    }
    if (result.off) {
      end();
      return;
    }
    state.current = result.state;
    setUntil(result.state.until);
    if (result.question) sendToExpert(p, result.question);
  }
  async function start() {
    if (disabled || session.current || document.hidden) return;
    setError("");
    onChange(true);
    setMode("loading");
    const token = new AbortController();
    session.current = token;
    const current = () => !token.signal.aborted && session.current === token;
    function fail(reason?: string) {
      if (current()) {
        end("failed");
        setError(reason || l.micError);
      }
    }
    const sendTailSilence = () => {
      window.clearTimeout(tailTimer.current);
      let left = 4;
      const step = () => {
        tailTimer.current = undefined;
        if (!current() || !cloud.current || cloud.current.localOnly) return;
        cloud.current.feed(new Float32Array(4000), 16000);
        lastCloudFeedAt.current = Date.now();
        if (--left > 0) tailTimer.current = window.setTimeout(step, 60);
      };
      step();
    };
    const handleGate = (res: GateAction, raw: Float32Array, rate: number) => {
      if (!current() || document.hidden) return;
      const live = cloud.current && !cloud.current.localOnly;
      switch (res.action) {
        case "flush": {
          window.clearTimeout(tailTimer.current);
          tailTimer.current = undefined;
          speakerAccepted.current = true;
          speakerLastAcceptedAt.current = Date.now();
          speakerRejecting.current = false;
          setSpeakerRejected(false);
          window.clearTimeout(rejectHintTimer.current);
          if (live && res.pcm) {
            const pcm = pcm16Base64ToFloat32(res.pcm);
            for (let i = 0; i < pcm.length; i += 4000) {
              cloud.current!.feed(pcm.subarray(i, i + 4000), 16000);
            }
            lastCloudFeedAt.current = Date.now();
            if (res.end) sendTailSilence();
          }
          break;
        }
        case "pass":
          window.clearTimeout(tailTimer.current);
          tailTimer.current = undefined;
          speakerLastAcceptedAt.current = Date.now();
          speakerRejecting.current = false;
          if (live) {
            cloud.current!.feed(raw, rate);
            lastCloudFeedAt.current = Date.now();
          }
          break;
        case "end":
          speakerLastAcceptedAt.current = Date.now();
          if (live) {
            cloud.current!.feed(raw, rate);
            sendTailSilence();
          }
          break;
        case "reject":
          speakerRejecting.current = true;
          setSpeakerRejected(true);
          setCaption((prev) =>
            prev?.speaker === "user" && !speakerAccepted.current
              ? undefined
              : prev,
          );
          window.clearTimeout(rejectHintTimer.current);
          rejectHintTimer.current = window.setTimeout(() => {
            if (current()) setSpeakerRejected(false);
          }, 2200);
          break;
        case "drop":
          // Send occasional zero PCM (no mic audio) so Qwen's 35s idle timer stays alive.
          if (live && Date.now() - lastCloudFeedAt.current >= 10000) {
            cloud.current!.feed(new Float32Array(1600), 16000);
            lastCloudFeedAt.current = Date.now();
          }
          break;
      }
    };
    const allowLocalText = (final: boolean) => {
      if (!speakerGate.current?.isActive) return true;
      if (!final)
        return !(speakerRejecting.current && !speakerAccepted.current);
      const ok =
        speakerAccepted.current ||
        Date.now() - speakerLastAcceptedAt.current <= 2500;
      speakerAccepted.current = false;
      speakerRejecting.current = false;
      if (!ok) {
        setCaption((prev) => (prev?.speaker === "user" ? undefined : prev));
      }
      return ok;
    };
    const openSpeakerGate = async (owner?: number) => {
      if (!owner || !supportsSpeakerId()) return null;
      const candidate = new SpeakerGateSession(owner);
      const active = await candidate.start();
      if (!active || !current()) {
        candidate.close();
        return null;
      }
      speakerGate.current = candidate;
      token.signal.addEventListener("abort", () => candidate.close(), {
        once: true,
      });
      return candidate;
    };
    try {
      const setup = props.realtime;
      if (setup?.owner && supportsQwen()) {
        const audio = new AudioContext();
        token.signal.addEventListener(
          "abort",
          () => {
            void audio.close().catch(() => {});
          },
          { once: true },
        );
        const soundReady = audio.resume().catch(() => {
          throw new Error(l.connectionErrors.playback);
        });
        const readSettings = async () => {
          try {
            return await cloudSettings(setup.owner);
          } catch {
            throw new Error(l.connectionErrors.keychain);
          }
        };
        const [settings] = await Promise.all([readSettings(), soundReady]);
        if (!current()) return;
        if (settings.voice) {
          if (settings.spent < 0 || settings.spent >= 30) {
            fail(l.budget);
            return;
          }
          const profile = speechProfile(
            preferences(setup.owner),
            props.expert,
            setup.topics,
          );
          voice.current.onStop();
          voice.current.onRealtime?.(true);
          const connect = (first = "") => {
            if (!current() || cloud.current || document.hidden) return;
            setCloudPhase("loading");
            const active = (): boolean => current() && cloud.current === call;
            const call = new QwenCall(setup.owner, audio, {
              context: (conversation.current ??= new VoiceContext()),
              state: (phase) => {
                if (active()) setCloudPhase(phase);
              },
              retry: (attempt) => {
                if (active()) setRetryAttempt(attempt);
              },
              primary: setup.primary,
              caption: (speaker, text) => {
                if (active())
                  setCaption(
                    text
                      ? {
                          speaker,
                          text:
                            speaker === "user" ? profile.correct(text) : text,
                        }
                      : undefined,
                  );
              },
              exit: () => {
                if (active()) end();
              },
              idle: () => {
                if (!active()) return;
                cloud.current = null;
                setRetryAttempt(0);
                waiting.current = false;
                setCaption(undefined);
                setCloudPhase("standby");
              },
              error: (limit, reason) => {
                if (active()) fail(connectionMessage(l, limit, reason));
              },
              ask: (raw) => {
                const p = voice.current;
                if (
                  !active() ||
                  p.disabled ||
                  p.blocked ||
                  document.hidden ||
                  waiting.current
                )
                  return false;
                const text = profile.correct(raw).trim();
                if (!text || text.length > 2000) return false;
                sendToExpert(p, text);
                return true;
              },
            });
            cloud.current = call;
            call.mute(!audibleRef.current);
            void call.start(settings.voice, profile.words, first);
          };
          const activeGate =
            setup.owner && supportsSpeakerId()
              ? await openSpeakerGate(setup.owner)
              : null;
          if (!current()) return;
          await source(token.signal, {
            audio,
            pcm: (buf, rate) => {
              if (!current() || document.hidden) return;
              if (activeGate?.isActive) activeGate.feed(buf, rate, handleGate);
              else cloud.current?.feed(buf, rate);
            },
            text: (text, final) => {
              if (!current() || document.hidden) return;
              const call = cloud.current;
              if (call && !call.localOnly) return;
              if (!allowLocalText(final)) return;
              const value = text.trim();
              if (!value) return;
              setCaption({ speaker: "user", text: value });
              if (!final) return;
              const wake = wakeInput(standby(), value, true, false, Date.now());
              if (wake.off) {
                end();
                return;
              }
              if (!wake.question && !wake.state.until) return;
              if (call) call.resumeWithSpeech(wake.question ?? "");
              else connect(wake.question);
            },
            level: (value) => {
              if (current()) level.current = value;
            },
            error: fail,
            close: () => {
              if (current()) end();
            },
          });
          if (current()) {
            setMode("on");
            connect();
          }
          return;
        }
        await audio.close();
        if (!current()) return;
      }
      const localGate =
        props.realtime?.owner && supportsSpeakerId()
          ? await openSpeakerGate(props.realtime.owner)
          : null;
      if (!current()) return;
      await source(token.signal, {
        ...(localGate && {
          pcm: (buf, rate) => {
            if (current() && !document.hidden)
              localGate.feed(buf, rate, handleGate);
          },
        }),
        text: (text, final) => {
          if (current() && allowLocalText(final)) hear(text, final);
        },
        level: (value) => {
          if (current()) level.current = value;
        },
        error: fail,
        close: () => {
          if (current()) end();
        },
      });
      if (current()) {
        state.current = { ...standby(), until: Date.now() + followUpMs };
        setUntil(state.current.until);
        setMode("on");
      }
    } catch (e) {
      fail(e instanceof Error && e.name === "Error" ? e.message : undefined);
    }
  }
  useLayoutEffect(() => {
    if (!open) return;
    const el = dialog.current!;
    el.showModal();
    const hide = () => {
      if (document.hidden) end();
    };
    const leave = () => end();
    window.addEventListener("pagehide", leave);
    document.addEventListener("visibilitychange", hide);
    return () => {
      window.removeEventListener("pagehide", leave);
      document.removeEventListener("visibilitychange", hide);
      release();
      voice.current.onStop();
      onChange(false);
      if (el.open) el.close();
    };
  }, [open, onChange, release, end]);
  useLayoutEffect(() => {
    const prev = prior.current;
    prior.current = { blocked, speaking, thread, scope };
    if (!open) return;
    if (
      disabled ||
      scope !== prev.scope ||
      (thread !== prev.thread && (prev.thread || !bindingThread.current))
    ) {
      end();
      return;
    }
    if (thread || (prev.blocked && !blocked)) bindingThread.current = false;
    if (mode !== "on") return;
    const freshReply =
      reply && (props.replyId ?? reply) !== lastReply.current ? reply : "";
    if (cloud.current) {
      cloud.current.mute(!audible);
      if (blocked) {
        window.clearTimeout(settle.current);
        settle.current = undefined;
      } else if (
        waiting.current &&
        (prev.blocked || settle.current !== undefined)
      ) {
        const request = cloud.current;
        if (freshReply) {
          window.clearTimeout(settle.current);
          settle.current = undefined;
          waiting.current = false;
          request.result(freshReply);
        } else if (settle.current === undefined) {
          // The final message can be published one render after the busy flag.
          settle.current = window.setTimeout(() => {
            settle.current = undefined;
            if (
              cloud.current === request &&
              waiting.current &&
              !voice.current.blocked
            ) {
              waiting.current = false;
              request.result("");
            }
          }, 600);
        }
      }
      return;
    }
    if (speaking || blocked) {
      state.current.until = 0;
      setUntil(0);
    }
    if (!blocked && prev.blocked && waiting.current) {
      waiting.current = false;
      if (freshReply) {
        setCaption({
          speaker: "assistant",
          text: plainTextForSpeech(freshReply),
        });
        if (audible) voice.current.onSpeak?.(freshReply);
      }
    }
    if (!blocked && !speaking && (prev.blocked || prev.speaking)) {
      // When playback stops mid-phrase, the recognizer still owes us a final transcript.
      state.current = {
        ...standby(),
        interrupting: state.current.interrupting,
        until: Date.now() + followUpMs,
      };
      setUntil(state.current.until);
    }
  }, [
    mode,
    open,
    disabled,
    scope,
    thread,
    blocked,
    speaking,
    reply,
    props.replyId,
    audible,
    end,
  ]);
  useEffect(() => {
    if (!until) return;
    const timer = window.setTimeout(
      () => {
        if (state.current.until === until) {
          state.current = standby();
          setCaption(undefined);
          setUntil(0);
        }
      },
      Math.max(0, until - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [until]);
  const phase =
    cloudPhase ??
    (mode === "on"
      ? speaking
        ? "speaking"
        : blocked
        ? "thinking"
        : until
        ? "listening"
        : "standby"
      : mode);
  const paused = mode === "paused";
  const failed = mode === "failed";
  return (
    <>
      <button
        type="button"
        className="octop-wake"
        disabled={disabled || blocked}
        aria-label={l.entry}
        title={props.entryTitle ?? l.entry}
        onClick={() => void start()}
      >
        <AudioLines size={16} />
        {l.entry}
      </button>
      {open &&
        createPortal(
          <dialog
            ref={dialog}
            className="octop-stage"
            data-phase={phase}
            aria-label={props.expert + " · " + l.title}
            onCancel={(e) => {
              e.preventDefault();
              end();
            }}
          >
            <Particles energy={level} phase={phase} />
            {mode === "on" && retryAttempt > 0 && (
              <div
                className="os-reconnect"
                role="status"
                aria-label={l.reconnecting}
              >
                {l.reconnecting} {retryAttempt}/3
              </div>
            )}
            {caption && !failed && !paused && <VoiceCaption {...caption} />}
            {mode === "on" &&
              retryAttempt === 0 &&
              (speakerRejected || (phase === "standby" && !caption)) && (
                <div className="os-reconnect" role="status">
                  {speakerRejected ? l.speakerRejected : l.standby}
                </div>
              )}
            {failed && error && (
              <div className="os-error" role="alert">
                {error}
              </div>
            )}
            <div className="os-controls">
              <button
                type="button"
                className="os-mic"
                aria-label={failed ? l.retry : paused ? l.resume : l.mute}
                aria-description={failed ? error : undefined}
                aria-pressed={!paused && !failed && mode === "on"}
                disabled={mode === "loading"}
                onClick={() =>
                  paused || failed ? void start() : end("paused")
                }
              >
                {failed ? <RotateCcw /> : paused ? <MicOff /> : <Mic />}
              </button>
              <button
                type="button"
                className="os-end"
                aria-label={l.stop}
                onClick={() => end()}
              >
                <PhoneOff />
              </button>
              <button
                type="button"
                aria-label={audible ? l.soundOff : l.soundOn}
                aria-pressed={audible}
                onClick={() => {
                  cloud.current?.mute(audible);
                  if (audible) props.onStop();
                  setSound(!audible);
                  props.onSound?.(!audible);
                }}
              >
                {audible ? <Volume2 /> : <VolumeX />}
              </button>
            </div>
          </dialog>,
          document.body,
        )}
    </>
  );
}
