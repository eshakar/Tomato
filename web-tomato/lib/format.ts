const whole = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });
const compact = new Intl.NumberFormat("en-IN", { notation: "compact", maximumFractionDigits: 1 });
const rupees = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function count(value: number): string {
  return whole.format(value);
}

export function short(value: number): string {
  return Math.abs(value) < 10_000 ? whole.format(value) : compact.format(value);
}

/** Single calls cost fractions of a paisa, so small amounts keep more digits. */
export function inr(value: string | number): string {
  const amount = Number(value);
  if (amount === 0) return "₹0";
  if (amount < 0.0001) return "under ₹0.0001";
  return `₹${amount < 1 ? amount.toFixed(4) : rupees.format(amount)}`;
}

export function percent(value: number | null | undefined): string {
  if (value === null || value === undefined) return "no data";
  const points = value * 100;
  return `${points > 0 && points < 10 ? points.toFixed(1) : points.toFixed(0)}%`;
}

export function ms(value: number | null | undefined): string {
  if (value === null || value === undefined) return "no data";
  return value < 1000 ? `${Math.round(value)} ms` : `${(value / 1000).toFixed(2)} s`;
}

export function clock(value: string | number, seconds = true): string {
  return new Date(value).toLocaleTimeString("en-IN", {
    hour: "2-digit",
    minute: "2-digit",
    second: seconds ? "2-digit" : undefined,
    hourCycle: "h23",
  });
}

export function moment(value: string): string {
  return new Date(value).toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

export function day(value: string): string {
  return new Date(value).toLocaleDateString("en-IN", { day: "numeric", month: "long" });
}

/** "all_providers_unavailable" to "all providers unavailable". */
export function words(code: string): string {
  return code.replaceAll("_", " ");
}

export function plural(amount: number, one: string, many = `${one}s`): string {
  return `${count(amount)} ${amount === 1 ? one : many}`;
}

/** "50%", "50% and 90%", "50%, 80% and 100%". */
export function percents(values: number[]): string {
  const shown = values.map((value) => `${value}%`);
  return shown.length > 1 ? `${shown.slice(0, -1).join(", ")} and ${shown[shown.length - 1]}` : (shown[0] ?? "");
}
