import {
  createContext,
  useContext,
  useLayoutEffect,
  type MutableRefObject,
} from "react";

export type VoiceComposer = {
  owner: number;
  agentId?: string | null;
  threadId?: string | null;
  occupied: boolean;
  recording: boolean;
};

// Keep the draft, attachments and text out of the voice surface. This ref is
// scoped to the mounted shell and is consulted only when a voice turn starts.
export const VoiceComposerContext =
  createContext<MutableRefObject<VoiceComposer | null> | null>(null);

export function useVoiceComposer(composer: VoiceComposer | null) {
  const ref = useContext(VoiceComposerContext);
  useLayoutEffect(() => {
    if (!ref || !composer) return;
    ref.current = composer;
    return () => {
      if (ref.current === composer) ref.current = null;
    };
  }, [ref, composer]);
}
