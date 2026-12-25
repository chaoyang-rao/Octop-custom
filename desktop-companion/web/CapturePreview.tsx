import { useEffect, useRef, useState, type PointerEvent } from "react";
import {
  applySolidRedactions,
  captureCopy,
  captureFileFromPixels,
  captureLocale,
  clampRect,
  nextRedaction,
  type Rect,
} from "./capture";

type Drag =
  | { kind: "create"; startX: number; startY: number }
  | { kind: "move"; index: number; offsetX: number; offsetY: number };

export function CapturePreview({
  source,
  onCancel,
  onConfirm,
}: {
  source: string;
  onCancel: () => void;
  onConfirm: (file: File) => void;
}) {
  const copy = captureCopy(captureLocale());
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const imageRef = useRef<HTMLImageElement | null>(null);
  const [rects, setRects] = useState<Rect[]>([]);
  const [draft, setDraft] = useState<Rect | null>(null);
  const [error, setError] = useState("");
  const drag = useRef<Drag | null>(null);
  const rectsRef = useRef(rects);
  rectsRef.current = rects;

  function paint() {
    const canvas = canvasRef.current;
    const image = imageRef.current;
    if (!canvas || !image) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.drawImage(image, 0, 0);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const painted = applySolidRedactions(
      pixels.data,
      canvas.width,
      canvas.height,
      draft ? [...rectsRef.current, draft] : rectsRef.current,
    );
    pixels.data.set(painted);
    ctx.putImageData(pixels, 0, 0);
  }

  useEffect(() => {
    const image = new Image();
    image.onload = () => {
      imageRef.current = image;
      const canvas = canvasRef.current;
      if (!canvas) return;
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      paint();
    };
    image.onerror = () => setError(copy.failed);
    image.src = source;
    return () => {
      image.onload = null;
      image.onerror = null;
      image.src = "";
      imageRef.current = null;
    };
  }, [source]);

  useEffect(() => {
    paint();
  }, [rects, draft]);

  function point(event: PointerEvent<HTMLCanvasElement>) {
    const canvas = canvasRef.current!;
    const box = canvas.getBoundingClientRect();
    return {
      x: ((event.clientX - box.left) / box.width) * canvas.width,
      y: ((event.clientY - box.top) / box.height) * canvas.height,
    };
  }

  function hitIndex(x: number, y: number) {
    for (let i = rectsRef.current.length - 1; i >= 0; i--) {
      const rect = rectsRef.current[i];
      if (
        x >= rect.x &&
        y >= rect.y &&
        x <= rect.x + rect.width &&
        y <= rect.y + rect.height
      )
        return i;
    }
    return -1;
  }

  async function confirm() {
    const canvas = canvasRef.current;
    const image = imageRef.current;
    if (!canvas || !image) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.drawImage(image, 0, 0);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const painted = applySolidRedactions(
      pixels.data,
      canvas.width,
      canvas.height,
      rectsRef.current,
    );
    onConfirm(captureFileFromPixels(painted, canvas.width, canvas.height));
  }

  return (
    <div className="capture-preview" role="dialog" aria-modal="true" aria-label={copy.title}>
      <div className="capture-preview-card">
        <strong>{copy.title}</strong>
        <p>{copy.hint}</p>
        <canvas
          ref={canvasRef}
          onPointerDown={(event) => {
            const { x, y } = point(event);
            const index = hitIndex(x, y);
            event.currentTarget.setPointerCapture(event.pointerId);
            drag.current =
              index >= 0
                ? {
                    kind: "move",
                    index,
                    offsetX: x - rectsRef.current[index].x,
                    offsetY: y - rectsRef.current[index].y,
                  }
                : { kind: "create", startX: x, startY: y };
          }}
          onPointerMove={(event) => {
            if (!drag.current || !canvasRef.current) return;
            const { x, y } = point(event);
            const canvas = canvasRef.current;
            if (drag.current.kind === "create") {
              setDraft(
                clampRect(
                  {
                    x: drag.current.startX,
                    y: drag.current.startY,
                    width: x - drag.current.startX,
                    height: y - drag.current.startY,
                  },
                  canvas.width,
                  canvas.height,
                ),
              );
              return;
            }
            const current = drag.current;
            setRects((value) =>
              value.map((rect, index) =>
                index === current.index
                  ? clampRect(
                      {
                        ...rect,
                        x: x - current.offsetX,
                        y: y - current.offsetY,
                      },
                      canvas.width,
                      canvas.height,
                    )
                  : rect,
              ),
            );
          }}
          onPointerUp={() => {
            const canvas = canvasRef.current;
            if (drag.current?.kind === "create" && draft && canvas) {
              const next = nextRedaction(
                rectsRef.current,
                draft,
                canvas.width,
                canvas.height,
              );
              if (next) setRects(next);
            }
            drag.current = null;
            setDraft(null);
          }}
        />
        {error && <small role="alert">{error}</small>}
        <div className="capture-preview-actions">
          <button type="button" onClick={() => setRects([])}>
            {copy.reset}
          </button>
          <button type="button" onClick={onCancel}>
            {copy.cancel}
          </button>
          <button type="button" className="primary" onClick={() => void confirm()}>
            {copy.confirm}
          </button>
        </div>
      </div>
    </div>
  );
}
