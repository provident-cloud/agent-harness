export const FPS = 30;
export const s = (seconds: number) => Math.round(seconds * FPS);

// Restrained palette: warm paper, one ink, one calm accent, one cost colour.
export const C = {
  bg: "#F6F4EF",
  ink: "#1E2430",
  muted: "#8A919C",
  line: "#C9CED6",
  card: "#FFFFFF",
  accent: "#2A7A7E", // local, free, safe
  accentSoft: "#DCECEC",
  cost: "#C7772A", // money spent
  costSoft: "#F5E6D6",
};

export const FONT =
  '"Helvetica Neue", Helvetica, Arial, system-ui, sans-serif';
