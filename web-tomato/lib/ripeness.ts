const STAGES: [number, [number, number, number]][] = [
  [0, [93, 148, 38]],
  [0.35, [179, 173, 31]],
  [0.6, [238, 130, 8]],
  [0.82, [221, 47, 12]],
  [1, [184, 10, 4]],
];

/** The colour of a tomato: green while the budget is untouched, deep red once it is used up. */
export function ripeness(used: number): string {
  const share = Math.min(1, Math.max(0, used));
  const next = Math.max(1, STAGES.findIndex(([at]) => share <= at));
  const [from, before] = STAGES[next - 1] as (typeof STAGES)[number];
  const [to, after] = STAGES[next] as (typeof STAGES)[number];
  const mix = (share - from) / (to - from);
  const channel = (index: 0 | 1 | 2) => Math.round(before[index] + (after[index] - before[index]) * mix);
  return `rgb(${channel(0)}, ${channel(1)}, ${channel(2)})`;
}
