import { interpolate, useCurrentFrame, Easing } from "remotion";
import { Box, Captions, Stage, Title } from "../components";
import { C, s } from "../theme";

const TASKS = ["Read long logs", "Search for code", "Write commit notes"];
const START = s(5.5);
const GAP = s(2.6);
const TRAVEL = 34;
const TARGET = { x: 1300, y: 430 };

export const PROBLEM_LEN = s(15);

export const ProblemScene: React.FC = () => {
  const frame = useCurrentFrame();
  const done = TASKS.filter((_, i) => frame > START + i * GAP + TRAVEL).length;
  const fill = interpolate(frame, [START + TRAVEL - 10, START + 2 * GAP + TRAVEL + 10], [0.12, 0.92], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  return (
    <Stage>
      <Title text="The problem" />
      <Box x={TARGET.x} y={TARGET.y} w={480} h={240} label="AI assistant" sub="powerful, and paid per task" size={50} delay={6} />
      {TASKS.map((t, i) => {
        const t0 = START + i * GAP;
        const p = interpolate(frame, [t0, t0 + TRAVEL], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
          easing: Easing.inOut(Easing.cubic),
        });
        const x0 = 440;
        const y0 = 300 + i * 150;
        const x = x0 + (TARGET.x - x0) * p;
        const y = y0 + (TARGET.y - y0) * p;
        const appear = interpolate(frame, [12 + i * 8, 24 + i * 8], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        const opacity = appear * (1 - interpolate(p, [0.75, 1], [0, 1], { extrapolateLeft: "clamp" }));
        return (
          <div
            key={t}
            style={{
              position: "absolute",
              left: x - 190,
              top: y - 50,
              width: 380,
              height: 100,
              borderRadius: 18,
              background: C.card,
              border: `3px solid ${C.line}`,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              fontSize: 36,
              fontWeight: 600,
              opacity,
              transform: `scale(${1 - 0.4 * p})`,
            }}
          >
            {t}
          </div>
        );
      })}
      {/* cost meter */}
      <div style={{ position: "absolute", left: TARGET.x - 300, top: 600, width: 600 }}>
        <div style={{ fontSize: 30, color: C.muted, marginBottom: 10 }}>
          Cost {done > 0 ? `· ${done} routine task${done > 1 ? "s" : ""}` : ""}
        </div>
        <div style={{ height: 30, borderRadius: 15, background: C.costSoft, overflow: "hidden" }}>
          <div style={{ width: `${fill * 100}%`, height: "100%", background: C.cost }} />
        </div>
      </div>
      <Captions
        duration={PROBLEM_LEN}
        cues={[
          { from: 0, text: "AI coding assistants are powerful, but each task costs money." },
          {
            from: s(6),
            text: "Much of their time goes to routine work: they read long logs, search for code, and write notes.",
          },
        ]}
      />
    </Stage>
  );
};
