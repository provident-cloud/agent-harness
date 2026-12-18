import React from "react";
import {
  AbsoluteFill,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
  Easing,
} from "remotion";
import { C, FONT } from "./theme";

export const Stage: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <AbsoluteFill style={{ backgroundColor: C.bg, fontFamily: FONT, color: C.ink }}>
    {children}
  </AbsoluteFill>
);

/** Fade + rise in at `delay` frames. */
export const useAppear = (delay = 0) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const p = spring({ frame: frame - delay, fps, config: { damping: 200 } });
  return { opacity: p, transform: `translateY(${(1 - p) * 24}px)` };
};

/** Fade the whole scene out over its last `len` frames. */
export const SceneFade: React.FC<{ duration: number; children: React.ReactNode }> = ({
  duration,
  children,
}) => {
  const frame = useCurrentFrame();
  const opacity = interpolate(
    frame,
    [0, 10, duration - 12, duration],
    [0, 1, 1, 0],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" },
  );
  return <AbsoluteFill style={{ opacity }}>{children}</AbsoluteFill>;
};

export type Cue = { from: number; text: string };

/** Narration on screen. Each cue shows from its frame until the next cue. */
export const Captions: React.FC<{ cues: Cue[]; duration: number }> = ({ cues, duration }) => {
  const frame = useCurrentFrame();
  const idx = cues.findLastIndex((c) => frame >= c.from);
  if (idx < 0) return null;
  const cue = cues[idx];
  const end = idx + 1 < cues.length ? cues[idx + 1].from : duration;
  const opacity = interpolate(frame, [cue.from, cue.from + 8, end - 6, end], [0, 1, 1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return (
    <AbsoluteFill style={{ justifyContent: "flex-end", alignItems: "center", paddingBottom: 70 }}>
      <div
        style={{
          opacity,
          maxWidth: 1500,
          textAlign: "center",
          fontSize: 44,
          lineHeight: 1.3,
          fontWeight: 500,
          color: C.ink,
          background: "rgba(255,255,255,0.88)",
          borderRadius: 18,
          padding: "22px 40px",
          boxShadow: "0 2px 12px rgba(30,36,48,0.08)",
        }}
      >
        {cue.text}
      </div>
    </AbsoluteFill>
  );
};

/** A labelled rounded box, absolutely positioned by its centre. */
export const Box: React.FC<{
  x: number;
  y: number;
  w?: number;
  h?: number;
  label: string;
  sub?: string;
  tone?: "plain" | "accent" | "cost" | "dashed";
  delay?: number;
  size?: number;
}> = ({ x, y, w = 340, h = 150, label, sub, tone = "plain", delay = 0, size = 40 }) => {
  const a = useAppear(delay);
  const border =
    tone === "accent" ? C.accent : tone === "cost" ? C.cost : tone === "dashed" ? C.muted : C.ink;
  const bg = tone === "accent" ? C.accentSoft : tone === "cost" ? C.costSoft : C.card;
  return (
    <div
      style={{
        position: "absolute",
        left: x - w / 2,
        top: y - h / 2,
        width: w,
        height: h,
        borderRadius: 24,
        border: `4px ${tone === "dashed" ? "dashed" : "solid"} ${border}`,
        background: bg,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        textAlign: "center",
        ...a,
      }}
    >
      <div style={{ fontSize: size, fontWeight: 700 }}>{label}</div>
      {sub ? <div style={{ fontSize: 26, color: C.muted, marginTop: 6 }}>{sub}</div> : null}
    </div>
  );
};

/** An arrow that draws itself from (x1,y1) to (x2,y2) starting at `delay`. */
export const Arrow: React.FC<{
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  delay?: number;
  len?: number;
  color?: string;
  dashed?: boolean;
  label?: string;
}> = ({ x1, y1, x2, y2, delay = 0, len = 20, color = C.ink, dashed = false, label }) => {
  const frame = useCurrentFrame();
  const p = interpolate(frame, [delay, delay + len], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.out(Easing.cubic),
  });
  if (p <= 0) return null;
  const ex = x1 + (x2 - x1) * p;
  const ey = y1 + (y2 - y1) * p;
  const ang = Math.atan2(y2 - y1, x2 - x1);
  const head = 22;
  const hx1 = ex - head * Math.cos(ang - 0.45);
  const hy1 = ey - head * Math.sin(ang - 0.45);
  const hx2 = ex - head * Math.cos(ang + 0.45);
  const hy2 = ey - head * Math.sin(ang + 0.45);
  return (
    <svg style={{ position: "absolute", inset: 0, overflow: "visible" }} width={1920} height={1080}>
      <line
        x1={x1}
        y1={y1}
        x2={ex}
        y2={ey}
        stroke={color}
        strokeWidth={6}
        strokeLinecap="round"
        strokeDasharray={dashed ? "16 14" : undefined}
      />
      <polygon points={`${ex},${ey} ${hx1},${hy1} ${hx2},${hy2}`} fill={color} />
      {label && p > 0.9 ? (
        <text
          x={(x1 + x2) / 2}
          y={(y1 + y2) / 2 - 18}
          textAnchor="middle"
          fontSize={26}
          fill={C.muted}
          fontFamily="inherit"
        >
          {label}
        </text>
      ) : null}
    </svg>
  );
};

export const Title: React.FC<{ text: string; y?: number; delay?: number; size?: number }> = ({
  text,
  y = 110,
  delay = 0,
  size = 64,
}) => {
  const a = useAppear(delay);
  return (
    <div
      style={{
        position: "absolute",
        top: y,
        width: "100%",
        textAlign: "center",
        fontSize: size,
        fontWeight: 700,
        letterSpacing: -1,
        ...a,
      }}
    >
      {text}
    </div>
  );
};
