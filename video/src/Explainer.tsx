import { AbsoluteFill, Series } from "remotion";
import { SceneFade } from "./components";
import { C, s } from "./theme";
import { TitleScene } from "./scenes/TitleScene";
import { ProblemScene, PROBLEM_LEN } from "./scenes/ProblemScene";
import { IdeaScene, IDEA_LEN } from "./scenes/IdeaScene";
import { ArchitectureScene, ARCH_LEN } from "./scenes/ArchitectureScene";
import { SafetyScene, SAFETY_LEN } from "./scenes/SafetyScene";
import { ResultScene, RESULT_LEN } from "./scenes/ResultScene";
import { CloseScene } from "./scenes/CloseScene";

const SCENES: [React.FC, number][] = [
  [TitleScene, s(5)],
  [ProblemScene, PROBLEM_LEN],
  [IdeaScene, IDEA_LEN],
  [ArchitectureScene, ARCH_LEN],
  [SafetyScene, SAFETY_LEN],
  [ResultScene, RESULT_LEN],
  [CloseScene, s(6)],
];

export const TOTAL_FRAMES = SCENES.reduce((n, [, d]) => n + d, 0);

// The paper background sits behind every scene, so fades never pass through black.
export const Explainer: React.FC = () => (
  <AbsoluteFill style={{ backgroundColor: C.bg }}>
  <Series>
    {SCENES.map(([Scene, d], i) => (
      <Series.Sequence key={i} durationInFrames={d}>
        <SceneFade duration={d}>
          <Scene />
        </SceneFade>
      </Series.Sequence>
    ))}
  </Series>
  </AbsoluteFill>
);
