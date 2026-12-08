/** Quick date-range presets for the Backtest Studio, clamped to real dataset coverage. */
const toDateInput = (value: Date) => value.toISOString().slice(0, 10);

export type DatePresetKey = "1M" | "3M" | "6M" | "1Y" | "YTD" | "MAX";
export const DATE_PRESETS: Array<{ key: DatePresetKey; label: string }> = [
  { key: "1M", label: "1M" },
  { key: "3M", label: "3M" },
  { key: "6M", label: "6M" },
  { key: "1Y", label: "1Y" },
  { key: "YTD", label: "YTD" },
  { key: "MAX", label: "Max available" },
];

/** Date range for a preset, clamped to the real dataset coverage [coverageStart, coverageEnd]. */
export const resolveDatePreset = (
  preset: DatePresetKey,
  coverage: { start: string; end: string },
  today: string = toDateInput(new Date()),
): { start: string; end: string } => {
  const end = coverage.end && coverage.end < today ? coverage.end : today;
  if (preset === "MAX") return { start: coverage.start, end };
  const anchor = new Date(`${end}T00:00:00Z`);
  const from = new Date(anchor);
  if (preset === "YTD") {
    from.setUTCMonth(0, 1);
  } else {
    const months = preset === "1M" ? 1 : preset === "3M" ? 3 : preset === "6M" ? 6 : 12;
    from.setUTCMonth(from.getUTCMonth() - months);
  }
  let start = toDateInput(from);
  if (coverage.start && start < coverage.start) start = coverage.start;
  return { start, end };
};

