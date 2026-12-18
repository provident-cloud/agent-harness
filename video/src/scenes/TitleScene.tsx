import { AbsoluteFill } from "remotion";
import { Stage, useAppear } from "../components";
import { C } from "../theme";

export const TitleScene: React.FC = () => {
  const a = useAppear(4);
  const b = useAppear(22);
  const bar = useAppear(14);
  return (
    <Stage>
      <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
        <div style={{ fontSize: 150, fontWeight: 800, letterSpacing: -4, ...a }}>Agent Harness</div>
        <div style={{ width: 160, height: 10, borderRadius: 5, background: C.accent, margin: "36px 0", ...bar }} />
        <div style={{ fontSize: 58, color: C.muted, ...b }}>Let expensive AI do expensive work.</div>
      </AbsoluteFill>
    </Stage>
  );
};
