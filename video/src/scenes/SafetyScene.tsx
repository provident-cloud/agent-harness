import { interpolate, useCurrentFrame, Easing } from "remotion";
import { Captions, Stage, Title, useAppear } from "../components";
import { C, s } from "../theme";

export const SAFETY_LEN = s(9);

const Key: React.FC<{ x: number; y: number; delay: number; label: string }> = ({ x, y, delay, label }) => {
  const frame = useCurrentFrame();
  const a = useAppear(delay);
  const turn = interpolate(frame, [delay + 18, delay + 34], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.inOut(Easing.cubic),
  });
  const done = turn >= 0.99;
  const col = done ? C.accent : C.ink;
  return (
    <div style={{ position: "absolute", left: x - 240, top: y - 90, width: 480, textAlign: "center", ...a }}>
      <svg width={320} height={120} viewBox="0 0 320 120">
        <g transform={`translate(${turn * 24} 0)`}>
          <circle cx={90} cy={60} r={34} fill="none" stroke={col} strokeWidth={12} />
          <rect x={122} y={54} width={110} height={12} rx={6} fill={col} />
          <rect x={196} y={54} width={12} height={34} rx={4} fill={col} />
          <rect x={218} y={54} width={12} height={26} rx={4} fill={col} />
        </g>
        <circle cx={290} cy={60} r={26} fill={C.accent} opacity={turn} />
        <path d="M278 60 l9 9 l16 -18" stroke="#fff" strokeWidth={6} fill="none" opacity={turn} />
      </svg>
      <div style={{ fontSize: 32, fontWeight: 600, color: col }}>{label}</div>
    </div>
  );
};

export const SafetyScene: React.FC = () => {
  const frame = useCurrentFrame();
  const open = interpolate(frame, [s(3.2), s(4.2)], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
    easing: Easing.inOut(Easing.cubic),
  });
  const gate = useAppear(4);
  const badge = useAppear(s(4.6));
  const GX = 1020;
  const GY = 420;
  return (
    <Stage>
      <Title text="Safe by default" />
      <Key x={330} y={340} delay={12} label="Approval 1: in the repo" />
      <Key x={330} y={590} delay={s(1.6)} label="Approval 2: on the computer" />
      {/* gate: frame and two doors */}
      <div style={{ position: "absolute", left: GX - 160, top: GY - 170, width: 320, height: 340, overflow: "hidden", ...gate }}>
        <div style={{ position: "absolute", inset: 0, border: `6px solid ${C.ink}`, borderRadius: 12 }} />
        <div
          style={{
            position: "absolute", left: 6, top: 6, width: 148, height: 328, background: C.line,
            transform: `translateX(${-open * 140}px)`, opacity: 1 - open * 0.7,
          }}
        />
        <div
          style={{
            position: "absolute", right: 6, top: 6, width: 148, height: 328, background: C.line,
            transform: `translateX(${open * 140}px)`, opacity: 1 - open * 0.7,
          }}
        />
        <div
          style={{
            position: "absolute", inset: 0, display: "flex", alignItems: "center", justifyContent: "center",
            fontSize: 34, fontWeight: 700, color: C.accent, opacity: open,
          }}
        >
          Starts work
        </div>
      </div>
      <div
        style={{
          position: "absolute", left: 1290, top: GY - 90, width: 500, height: 180, borderRadius: 24,
          border: `4px solid ${C.accent}`, background: C.accentSoft, display: "flex", alignItems: "center",
          justifyContent: "center", textAlign: "center", fontSize: 40, fontWeight: 700, padding: 20, ...badge,
        }}
      >
        A person merges every change
      </div>
      <Captions
        duration={SAFETY_LEN}
        cues={[
          { from: 0, text: "Teams can let it fix simple issues without supervision." },
          { from: s(3.3), text: "It starts only after two separate approvals, and a person always merges the work." },
        ]}
      />
    </Stage>
  );
};
