// Time helpers. All rules are in America/Los_Angeles (quiet hours, the
// Sunday digest); everything stored is UTC.

export const PACIFIC = "America/Los_Angeles";

export interface PacificParts {
  date: string; // YYYY-MM-DD
  weekday: number; // 0 = Sunday
  hour: number;
  minute: number;
}

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

export function pacificParts(now: Date): PacificParts {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: PACIFIC,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(now);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  return {
    date: `${get("year")}-${get("month")}-${get("day")}`,
    weekday: WEEKDAYS.indexOf(get("weekday")),
    hour: Number(get("hour")),
    minute: Number(get("minute")),
  };
}

/** Quiet hours are 22:00 to 07:00 Pacific. */
export function isQuietHours(now: Date): boolean {
  const { hour } = pacificParts(now);
  return hour >= 22 || hour < 7;
}

/** The Sunday digest is due from 17:30 Pacific until midnight. */
export function digestDue(now: Date): boolean {
  const p = pacificParts(now);
  return p.weekday === 0 && p.hour * 60 + p.minute >= 17 * 60 + 30;
}

export function minutesBetween(earlier: Date, later: Date): number {
  return (later.getTime() - earlier.getTime()) / 60000;
}

export function humanize(minutes: number): string {
  if (minutes < 60) return `${Math.max(0, Math.floor(minutes))} minutes`;
  const hours = minutes / 60;
  if (hours < 48) return `${Math.round(hours)} hours`;
  return `${Math.round(hours / 24)} days`;
}
