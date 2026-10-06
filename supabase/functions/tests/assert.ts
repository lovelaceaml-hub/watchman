// Minimal assertions (keeps the tests free of remote imports).
export function assert(cond: unknown, msg = "assertion failed"): asserts cond {
  if (!cond) throw new Error(msg);
}
export function assertFalse(cond: unknown, msg = "expected false"): void {
  if (cond) throw new Error(msg);
}
export function assertEquals(actual: unknown, expected: unknown, msg = ""): void {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${msg ? msg + ": " : ""}expected ${e}, got ${a}`);
}
export function assertMatch(actual: string, re: RegExp): void {
  if (!re.test(actual)) throw new Error(`expected ${actual} to match ${re}`);
}
export function assertStringIncludes(actual: string, part: string): void {
  if (!actual.includes(part)) throw new Error(`expected "${actual}" to include "${part}"`);
}
