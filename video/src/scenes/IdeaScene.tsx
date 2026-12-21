import { interpolate, useCurrentFrame, Easing } from "remotion";
import { Box, Captions, Stage, Title } from "../components";
import { C, s } from "../theme";

const CARDS = [
  { t: "Read logs", hard: false },
  { t: "Search code", hard: false },
  { t: "Hard bug", hard: true },
  { t: "Write notes", hard: false },
];
const MAIN = { x: 1320, y: 330 };
const LOCAL = { x: 1320, y: 620 };

export const IDEA_LEN = s(10);

export const IdeaScene: React.FC = () => {
  const frame = useCurrentFrame();
  return (
    <Stage>
      <Title text="The idea" />
      <Box x={MAIN.x} y={MAIN.y} w={520} h={170} label="AI assistant" sub="keeps the hard problems" tone="cost" delay={4} />
      <Box x={LOCAL.x} y={LOCAL.y} w={520} h={170} label="Local models" sub="on your own computers · free" tone="accent" delay={14} />
      {CARDS.map((c, i) => {
        const t0 = s(1.6) + i * 18;
        const p = interpolate(frame, [t0, t0 + 30], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
          easing: Easing.inOut(Easing.cubic),
        });
        const target = c.hard ? MAIN : LOCAL;
        const x0 = 430;
        const y0 = 260 + i * 120;
        const tx = target.x - 390;
        const ty = target.y + (c.hard ? 0 : (i === 0 ? -72 : i === 1 ? 0 : 72));
        const x = x0 + (tx - x0) * p;
        const y = y0 + (ty - y0) * p;
        const appear = interpolate(frame, [6 + i * 5, 18 + i * 5], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        return (
          <div
            key={c.t}
            style={{
              position: "absolute",
              left: x - 140,
              top: y - 40,
              width: 280,
              height: 80,
              borderRadius: 16,
              background: C.card,
              border: `3px solid ${c.hard ? C.cost : p > 0.95 ? C.accent : C.line}`,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              fontSize: 32,
              fontWeight: 600,
              opacity: appear,
              transform: `scale(${1 - 0.3 * p})`,
            }}
          >
            {c.t}
          </div>
        );
      })}
      <Captions
        duration={IDEA_LEN}
        cues={[
          { from: 0, text: "Agent Harness sends that routine work to small AI models on the team's own computers." },
          { from: s(5.5), text: "They cost nothing to run." },
        ]}
      />
    </Stage>
  );
};
