import { useEffect, useRef } from "react";
import { makePlasma } from "./plasma";

const TAU = 2 * Math.PI;
const colours = ["#22b9ff", "#5cfff9", "#8caeff", "#9565ff", "#e57cff"];
function starSprite(colour: string) {
  const el = document.createElement("canvas");
  el.width = el.height = 64;
  const g = el.getContext("2d")!;
  const light = g.createRadialGradient(32, 32, 0, 32, 32, 32);
  for (const [p, c] of [
    [0, "white"],
    [0.08, colour],
    [0.22, colour + "60"],
    [0.57, colour + "15"],
    [1, colour + "00"],
  ] as const)
    light.addColorStop(p, c);
  g.fillStyle = light;
  g.fillRect(0, 0, 64, 64);
  return el;
}

export function Particles({
  energy,
  phase,
}: {
  energy: { current: number };
  phase: string;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const volume = useRef<HTMLCanvasElement>(null);
  const state = useRef(phase);
  state.current = phase;
  useEffect(() => {
    const field = ref.current,
      orb = volume.current;
    const g = field?.getContext("2d");
    if (!field || !orb || !g) return;
    let plasma = makePlasma(orb);
    const lost = (event: Event) => {
      event.preventDefault();
      plasma = null;
    };
    const restore = () => {
      plasma = makePlasma(orb);
    };
    orb.addEventListener("webglcontextlost", lost);
    orb.addEventListener("webglcontextrestored", restore);
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    let seed = 429;
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    const stars = Array.from({ length: 1800 }, () => ({
      x: random(),
      y: random(),
      size: random() ** 3,
      a: random() * TAU,
    }));
    const dust = Array.from({ length: 6200 }, () => ({
      angle: random() * TAU,
      distance: random(),
      life: random(),
      jitter: random() - 0.5,
      index: Math.floor(random() * 5),
    }));
    const sprites = colours.map(starSprite);
    const flashes: number[] = [];
    let w = 0,
      h = 0,
      x = 0,
      y = 0,
      r = 0,
      tx = 0,
      ty = 0,
      px = 0,
      py = 0,
      amp = 0,
      think = 0,
      talk = 0;
    let last = 0,
      time = 0,
      frame = 0,
      previous = "";
    const resize = () => {
      w = field.clientWidth;
      h = field.clientHeight;
      x = w / 2;
      y = (h - Math.max(110, h * 0.158)) * 0.51;
      r = Math.max(8, Math.min(w * 0.307, h * 0.254, (y - 14) / 1.54));
      const scale = Math.min(1.55, window.devicePixelRatio || 1);
      field.width = w * scale;
      field.height = h * scale;
      g.setTransform(scale, 0, 0, scale, 0, 0);
      orb.width = orb.height = Math.max(
        2,
        Math.min(1024, Math.round(3.5 * r * scale)),
      );
      Object.assign(orb.style, {
        top: y + "px",
        left: x + "px",
        width: 3.5 * r + "px",
        height: 3.5 * r + "px",
      });
    };
    const observer = new ResizeObserver(resize);
    observer.observe(field);
    resize();
    const pointer = (event: PointerEvent) => {
      tx = event.clientX / w - 0.5;
      ty = event.clientY / h - 0.5;
    };
    window.addEventListener("pointermove", pointer);
    function draw(ms: number) {
      frame = requestAnimationFrame(draw);
      if (
        !g ||
        !orb ||
        document.hidden ||
        r <= 0 ||
        ms - last < (reduced.matches ? 250 : 25)
      )
        return;
      const dt = Math.min((ms - last) * 0.001, 0.065);
      last = ms;
      const phase = state.current;
      const muted = phase === "paused" || phase === "failed";
      const aiming = phase === "thinking" || phase === "loading";
      think += ((aiming ? 1 : 0) - think) * 0.105;
      talk += ((phase === "speaking" ? 1 : 0) - talk) * 0.12;
      const level = muted
        ? 0
        : Math.min(
            1,
            Math.max(
              energy.current,
              talk *
                (0.45 + 0.16 * Math.cos(time * 7) + 0.18 * Math.sin(time * 9)),
            ),
          );
      amp += (level - amp) * (level > amp ? 0.36 : 0.12);
      if (!reduced.matches) {
        time += dt * (muted ? 0.22 : 0.88 + think * 0.94 + amp * 1.23);
        px += (tx - px) * 0.052;
        py += (ty - py) * 0.052;
        if (
          (phase !== previous || level > 0.5) &&
          ms - (flashes.at(-1) ?? -1000) > 380
        )
          flashes.push(ms);
      }
      previous = phase;
      const radius = r * (0.985 + amp * 0.12 + 0.025 * Math.sin(time * 2.1));
      const cx = x + px * r * 0.075,
        cy = y + py * r * 0.075;
      orb.style.transform =
        "translate(-50%, -50%) translate(" +
        (cx - x) +
        "px," +
        (cy - y) +
        "px) scale(" +
        radius / r +
        ")";
      plasma?.render(time, amp, think, talk, px, py);
      g.clearRect(0, 0, w, h);
      g.globalCompositeOperation = "lighter";
      const density = Math.min(1, 0.25 + w / 1450);
      const spark = (
        sx: number,
        sy: number,
        size: number,
        id: number,
        alpha: number,
      ) => {
        g.globalAlpha = Math.min(1, Math.max(0, alpha));
        g.drawImage(sprites[id], sx - size, sy - size, 2 * size, 2 * size);
      };
      for (let i = 0; i < stars.length * density; i++) {
        const s = stars[i];
        const sx =
          (s.x * w + Math.sin(time * 0.19 + s.a) * 10 + px * s.size * 36 + w) %
          w;
        const sy =
          (s.y * h + Math.cos(time * 0.23 + s.a) * 7 + py * s.size * 33 + h) %
          h;
        const flicker = 0.53 + 0.45 * Math.cos(time * 1.25 + s.a);
        if (i % 14 === 0) spark(sx, sy, 3 + s.size * 8, i % 5, flicker * 0.82);
        else {
          g.globalAlpha = flicker * 0.72;
          g.fillStyle = colours[i % 5];
          g.fillRect(sx, sy, 0.6 + s.size, 0.6 + s.size);
        }
      }
      g.save();
      g.translate(cx, cy);
      g.rotate(-0.22 + 0.12 * Math.sin(time * 0.39) + px * 0.12);
      g.scale(radius, radius);
      // The rotating outer disk extends the orbit into the window corners.
      for (let side = 0; side < 2; side++) {
        const flip = side ? 1 : -1;
        const fade = g.createLinearGradient(0, 0, flip * 3.6, 0);
        fade.addColorStop(0, "#3953ff00");
        fade.addColorStop(0.3, side ? "#9e63ff" : "#36daff");
        fade.addColorStop(1, "#484cff00");
        g.strokeStyle = fade;
        for (let k = 0; k < 28; k++) {
          const v = k / 27 - 0.5;
          g.beginPath();
          for (let n = 0; n <= 110; n++) {
            const u = n / 110,
              angle = u * 3.33 + 0.43 + v * (0.3 + u * 0.35) + time * 0.28;
            const d = 1 + u * u * 3.6 + v * 0.24;
            const sx = flip * Math.cos(angle) * d;
            const sy =
              flip *
                Math.sin(angle) *
                d *
                (0.3 + 0.11 * v + 0.06 * Math.sin(time * 0.7 + v * 4)) +
              0.22 * v;
            if (n) g.lineTo(sx, sy);
            else g.moveTo(sx, sy);
          }
          g.globalAlpha = 0.07 + 0.03 * Math.cos(time * 2 + v * 14);
          g.lineWidth = 0.76 / radius;
          g.stroke();
        }
      }
      if (!plasma) {
        // Lightweight glass and filament fallback on machines without WebGL.
        const glow = g.createRadialGradient(0, 0, 0.01, 0, 0, 1.38);
        glow.addColorStop(0, "#052577");
        glow.addColorStop(0.51, "#346ff343");
        glow.addColorStop(0.67, "#73baffaa");
        glow.addColorStop(1, "#3757ff00");
        g.globalAlpha = 0.86;
        g.fillStyle = glow;
        g.fillRect(-1.4, -1.4, 2.8, 2.8);
        for (let k = 0; k < 66; k++) {
          g.beginPath();
          for (let j = 0; j <= 160; j++) {
            const a = (TAU * j) / 160;
            const rr =
              0.85 +
              0.11 * Math.sin(3 * a + time + k * 0.05) +
              0.07 * Math.sin(5 * a - time * 1.5 + k * 0.1) +
              k * 0.002;
            g.lineTo(Math.cos(a) * rr, Math.sin(a) * rr);
          }
          g.closePath();
          g.lineWidth = 1 / radius;
          g.globalAlpha = 0.31;
          g.strokeStyle = colours[k % 5];
          g.stroke();
        }
      }
      g.restore();
      const tilt = -0.22 + 0.12 * Math.sin(time * 0.39) + px * 0.12,
        c = Math.cos(tilt),
        s = Math.sin(tilt);
      // Backlit orbital dust.
      for (let n = 0; n < 2; n++) {
        const flip = n === 0 ? -1 : 1;
        const stretch = Math.min(w * 0.57, radius * 3.4);
        for (let i = n; i < dust.length * density; i += 2) {
          const p = dust[i];
          const u = (p.life + time * 0.064) % 1;
          const arc = flip * (0.86 + u * (stretch / radius - 0.86));
          const ry =
            (0.29 * Math.sin(3.3 * u + time * 0.65) +
              0.26 * Math.sin(5.9 * u - time * 0.4) +
              p.jitter *
                0.67 *
                (0.45 + Math.abs(Math.sin(4 * u + time * 0.7)))) *
            (1 + 0.36 * amp);
          const sy = flip * ry + 0.025 * Math.sin(p.angle + time);
          const sx = cx + radius * (arc * c - sy * s),
            yy = cy + radius * (arc * s + sy * c);
          const a = (1 - u) * (0.32 + 0.54 * p.distance);
          const index = n ? 3 : 0;
          if (i % 20 < 2) spark(sx, yy, 2 + 7 * p.distance, index, a * 0.7);
          else {
            g.fillStyle = colours[index + (i % 5 === 0 ? 1 : 0)];
            g.globalAlpha = a;
            g.fillRect(sx, yy, 1.15, 1.15);
          }
        }
      }
      // Depth-projected tangential trails and an alternating inward/outward pulse.
      for (let i = 0; i < dust.length * density; i++) {
        const p = dust[i],
          band = i % 3;
        const a =
          p.angle +
          time * (0.15 + 0.56 * (1 - p.distance)) * (band === 1 ? -1 : 1);
        const z = Math.sin(a),
          b = Math.cos(a);
        let d = 1.1 + p.distance * p.distance * 2.9;
        let shrink =
          0.31 + 0.14 * p.jitter + 0.06 * Math.sin(time * 0.7 + p.jitter * 4);
        if (band === 1) {
          d =
            0.93 + p.jitter * 0.3 + 0.1 * Math.sin(4 * a + time + p.life * 0.7);
          shrink = 1.04;
        }
        if (band === 2) {
          const u = (p.life + time * 0.18) % 1;
          d = 0.8 + (think > 0.5 ? 1 - u : u) ** 2 * 1.75;
          shrink = 1;
        }
        const vx = d * b,
          vy = d * z * shrink + p.jitter * 0.19;
        const sx = cx + radius * (vx * c - vy * s),
          sy = cy + radius * (vx * s + vy * c);
        if (sx < 0 || sy < 0 || sx > w || sy > h) continue;
        const brightness =
          (0.48 + 0.41 * Math.sin(p.angle * 9 + time * 1.8)) *
          (0.45 + p.life * 0.54);
        const color = b < 0 ? p.index % 3 : 2 + (p.index % 3);
        if (i % 13 === 0)
          spark(sx, sy, 2 + p.life * 6 + amp * 3, color, brightness);
        else {
          g.globalAlpha = brightness;
          g.fillStyle = colours[color];
          const size = 0.52 + 1.02 * p.life;
          g.fillRect(sx, sy, size, size);
        }
        if (i % 19 === 0 && band !== 1) {
          const tail = (0.009 + 0.035 * p.life + amp * 0.07) * radius;
          g.globalAlpha = brightness * 0.72;
          g.strokeStyle = colours[color];
          g.lineWidth = 0.86;
          g.beginPath();
          g.moveTo(sx, sy);
          g.lineTo(
            sx + tail * (z * c + b * shrink * s),
            sy + tail * (z * s - b * shrink * c),
          );
          g.stroke();
        }
      }
      if (flashes.length && ms - flashes[0] > 1550) flashes.shift();
      for (const born of flashes) {
        const u = Math.min(1, (ms - born) / 1550);
        for (let i = 0; i < 460; i++) {
          const p = dust[i];
          const a = p.angle + u * 0.45;
          const d = r * (0.89 + (1 - (1 - u) ** 2) * (0.62 + 1.5 * p.distance));
          spark(
            cx + d * Math.cos(a),
            cy + d * Math.sin(a),
            2 + 5 * p.life,
            i % 5,
            (1 - u) ** 2 * 0.84,
          );
        }
      }
      g.globalAlpha = 1;
    }
    frame = requestAnimationFrame(draw);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener("pointermove", pointer);
      orb.removeEventListener("webglcontextlost", lost);
      orb.removeEventListener("webglcontextrestored", restore);
      plasma?.dispose();
    };
  }, [energy]);
  return (
    <>
      <canvas ref={ref} className="os-field" aria-hidden="true" />
      <canvas ref={volume} className="os-volume" aria-hidden="true" />
    </>
  );
}
