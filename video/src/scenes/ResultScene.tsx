import { Captions, Stage, Title, useAppear } from "../components";
import { C, s } from "../theme";

export const RESULT_LEN = s(9);

const Stat: React.FC<{ x: number; delay: number; top: string; big: string; color: string }> = ({
  x, delay, top, big, color,
}) => {
  const a = useAppear(delay);
  return (
    <div
      style={{
        position: "absolute", left: x - 240, top: 300, width: 480, height: 300, borderRadius: 28,
        background: C.card, border: `4px solid ${C.line}`, display: "flex", flexDirection: "column",
        alignItems: "center", justifyContent: "center", ...a,
      }}
    >
      <div style={{ fontSize: 36, color: C.muted }}>{top}</div>
      <div style={{ fontSize: 88, fontWeight: 800, color, marginTop: 10, letterSpacing: -2 }}>{big}</div>
    </div>
  );
};

export const ResultScene: React.FC = () => (
  <Stage>
    <Title text="The result" />
    <Stat x={420} delay={10} top="Routine work" big="Free" color={C.accent} />
    <Stat x={960} delay={30} top="Every cost" big="Visible" color={C.cost} />
    <Stat x={1500} delay={50} top="Same setup on" big="Any Mac" color={C.ink} />
    <Captions
      duration={RESULT_LEN}
      cues={[
        { from: 0, text: "The result: the expensive assistant spends its time on the hard problems," },
        { from: s(4.5), text: "and the team sees what each task cost." },
      ]}
    />
  </Stage>
);
