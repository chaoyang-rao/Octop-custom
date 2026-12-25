import "./VoiceCaption.css";

export function VoiceCaption({
  speaker,
  text,
}: {
  speaker: "user" | "assistant";
  text: string;
}) {
  const caption = text.trim();
  if (!caption) return null;
  return (
    <div
      className="os-caption"
      data-speaker={speaker}
      role="status"
      aria-atomic="false"
    >
      <span dir="auto">{caption}</span>
    </div>
  );
}
