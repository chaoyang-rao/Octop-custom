import { downsampleToPcm16 } from "../../utils/pcmCapture";

export type SpeakerStatus = {
  available: boolean;
  enrolled: boolean;
  enabled: boolean;
  clips: number;
  target: number;
};

export type EnrollPoll = {
  active: boolean;
  recording: boolean;
  level: number;
  duration: number;
  count: number;
  target: number;
};

export type EnrollResult = {
  ok: boolean;
  count?: number;
  target?: number;
  completed?: boolean;
  duration?: number;
  error?: string;
};

export type GateAction =
  | { action: "pass" }
  | { action: "drop" }
  | { action: "end" }
  | { action: "reject"; score?: number }
  | { action: "flush"; pcm: string; end?: boolean; score?: number };

type Port = { postMessage(payload: Record<string, unknown>): Promise<unknown> };

function port() {
  return (
    window as Window & {
      webkit?: {
        messageHandlers?: { octopSpeaker?: Port };
      };
    }
  ).webkit?.messageHandlers?.octopSpeaker;
}

export const supportsSpeakerId = () => !!port();

export function speakerStatus(owner: number): Promise<SpeakerStatus> {
  return port()!.postMessage({ owner, op: "status" }) as Promise<SpeakerStatus>;
}

export function setSpeakerEnabled(
  owner: number,
  enabled: boolean,
): Promise<SpeakerStatus> {
  return port()!.postMessage({
    owner,
    op: "setEnabled",
    enabled,
  }) as Promise<SpeakerStatus>;
}

export function deleteSpeaker(owner: number): Promise<SpeakerStatus> {
  return port()!.postMessage({ owner, op: "delete" }) as Promise<SpeakerStatus>;
}

export function pcm16Base64ToFloat32(encoded: string): Float32Array {
  const bytes = Uint8Array.from(atob(encoded), (c) => c.charCodeAt(0));
  const pcm = new Int16Array(
    bytes.buffer,
    bytes.byteOffset,
    bytes.byteLength >> 1,
  );
  return Float32Array.from(pcm, (n) => n / 32768);
}

export function float32ToPcm16Base64(
  samples: Float32Array,
  sampleRate: number,
): string {
  const pcm = downsampleToPcm16(samples, sampleRate);
  const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

export class SpeakerEnrollSession {
  readonly session = crypto.randomUUID();
  private closed = false;
  private readonly owner: number;
  constructor(owner: number) {
    this.owner = owner;
  }

  start(): Promise<{ ok: boolean; count: number; target: number }> {
    return port()!.postMessage({
      owner: this.owner,
      op: "enrollStart",
      session: this.session,
    }) as Promise<{ ok: boolean; count: number; target: number }>;
  }

  next(): Promise<{ ok: boolean; count: number; target: number }> {
    return port()!.postMessage({
      owner: this.owner,
      op: "enrollNext",
      session: this.session,
    }) as Promise<{ ok: boolean; count: number; target: number }>;
  }

  poll(): Promise<EnrollPoll> {
    return port()!.postMessage({
      owner: this.owner,
      op: "enrollPoll",
      session: this.session,
    }) as Promise<EnrollPoll>;
  }

  finishClip(): Promise<EnrollResult> {
    return port()!.postMessage({
      owner: this.owner,
      op: "enrollFinishClip",
      session: this.session,
    }) as Promise<EnrollResult>;
  }

  cancel(): void {
    if (this.closed) return;
    this.closed = true;
    void port()
      ?.postMessage({
        owner: this.owner,
        op: "enrollCancel",
        session: this.session,
      })
      .catch(() => {});
  }
}

export class SpeakerGateSession {
  readonly session = crypto.randomUUID();
  private closed = false;
  private inflight = 0;
  private active = false;
  private readonly owner: number;
  constructor(owner: number) {
    this.owner = owner;
  }

  get isActive() {
    return this.active && !this.closed;
  }

  async start(): Promise<boolean> {
    if (this.closed || !port()) return false;
    try {
      const res = (await port()!.postMessage({
        owner: this.owner,
        op: "gateStart",
        session: this.session,
      })) as { active?: boolean };
      this.active = !this.closed && res?.active === true;
      return this.active;
    } catch {
      return false;
    }
  }

  feed(
    samples: Float32Array,
    sampleRate: number,
    onAction: (res: GateAction, raw: Float32Array, rate: number) => void,
  ): void {
    if (!this.isActive || this.inflight >= 24) return;
    const pcm = float32ToPcm16Base64(samples, sampleRate);
    if (!pcm) return;
    const copy = samples.slice();
    this.inflight++;
    void port()!
      .postMessage({
        owner: this.owner,
        op: "gateFeed",
        session: this.session,
        pcm,
      })
      .then((res) => {
        if (!this.closed && res && typeof res === "object" && "action" in res) {
          onAction(res as GateAction, copy, sampleRate);
        }
      })
      .catch(() => {
        if (!this.closed) onAction({ action: "pass" }, copy, sampleRate);
      })
      .finally(() => {
        this.inflight--;
      });
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    this.active = false;
    void port()
      ?.postMessage({
        owner: this.owner,
        op: "gateStop",
        session: this.session,
      })
      .catch(() => {});
  }
}
