import { AbsoluteFill } from "remotion";
import { Stage, useAppear } from "../components";
import { C } from "../theme";

export const CloseScene: React.FC = () => {
  const a = useAppear(4);
  const b = useAppear(20);
  return (
    <Stage>
      <AbsoluteFill style={{ justifyContent: "center", alignItems: "center" }}>
        <div style={{ fontSize: 130, fontWeight: 800, letterSpacing: -4, ...a }}>Agent Harness</div>
        <div style={{ fontSize: 56, color: C.accent, marginTop: 30, fontWeight: 600, ...b }}>
          Use expensive AI only where it is necessary.
        </div>
      </AbsoluteFill>
    </Stage>
  );
};
