import { Arrow, Box, Captions, Stage, Title } from "../components";
import { C, s } from "../theme";

export const ARCH_LEN = s(25);

// Row 1, left to right: Developer -> Assistant -> Harness -> Local models.
// Row 2, under the harness: Cost log; under local models: Cloud backup.
const Y1 = 360;
const Y2 = 640;
const DEV = 250;
const MAIN = 720;
const HAR = 1200;
const LOC = 1650;

const T = {
  dev: 6,
  main: 26,
  a1: 46,
  har: s(5.5),
  a2: s(6.3),
  loc: s(10.3),
  a3: s(11),
  cloud: s(14.5),
  a4: s(15.3),
  log: s(20),
  a5: s(20.7),
};

export const ArchitectureScene: React.FC = () => (
  <Stage>
    <Title text="How it works" />
    <Box x={DEV} y={Y1} w={280} h={150} label="Developer" delay={T.dev} />
    <Box x={MAIN} y={Y1} w={320} h={150} label="Main assistant" sub="paid AI" tone="cost" delay={T.main} size={38} />
    <Box x={HAR} y={Y1} w={320} h={150} label="Harness" sub="this toolkit" tone="accent" delay={T.har} />
    <Box x={LOC} y={Y1} w={300} h={150} label="Local models" sub="free" tone="accent" delay={T.loc} size={38} />
    <Box x={LOC} y={Y2} w={300} h={150} label="Cloud backup" sub="only when needed" tone="dashed" delay={T.cloud} size={38} />
    <Box x={HAR} y={Y2} w={320} h={150} label="Cost log" sub="every task, recorded" delay={T.log} />

    <Arrow x1={DEV + 150} y1={Y1} x2={MAIN - 170} y2={Y1} delay={T.a1} />
    <Arrow x1={MAIN + 170} y1={Y1} x2={HAR - 170} y2={Y1} delay={T.a2} label="routine task" color={C.accent} />
    <Arrow x1={HAR + 170} y1={Y1} x2={LOC - 160} y2={Y1} delay={T.a3} color={C.accent} />
    <Arrow x1={HAR + 120} y1={Y1 + 80} x2={LOC - 160} y2={Y2 - 20} delay={T.a4} color={C.muted} dashed />
    <Arrow x1={HAR} y1={Y1 + 80} x2={HAR} y2={Y2 - 80} delay={T.a5} />

    <Captions
      duration={ARCH_LEN}
      cues={[
        { from: 0, text: "The developer works with the main assistant as usual." },
        { from: s(5), text: "When a task is routine, the assistant gives it to the harness." },
        { from: s(10), text: "The harness runs it on a local model." },
        { from: s(14), text: "If that model is not available, a backup model in the cloud does the work." },
        { from: s(19.5), text: "Every task goes into a cost log." },
      ]}
    />
  </Stage>
);
