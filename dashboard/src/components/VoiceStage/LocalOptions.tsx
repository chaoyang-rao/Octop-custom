import { useTranslation } from "react-i18next";
import {
  playDesktopSpeech,
  stopDesktopSpeech,
} from "../../utils/desktopSpeech";
import { VoicePreferences, type Preview } from "./VoicePreferences";

const preview: Preview = (text, done) => {
  if (
    !playDesktopSpeech(
      text,
      () => done(true),
      () => done(false),
      0,
    )
  )
    done(false);
  return stopDesktopSpeech;
};
export function LocalOptions({ owner }: { owner: number }) {
  const { i18n } = useTranslation();
  return (
    <VoicePreferences
      owner={owner}
      preview={preview}
      english={i18n.language?.startsWith("en")}
    />
  );
}
