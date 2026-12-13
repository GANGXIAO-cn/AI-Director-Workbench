// A reserved code still counts after archival. Recovery labels can contain several
// unrelated numbers (including dates) and never represent a sequence number.
export function nextEpisodeCode(codes: string[]) {
  const series = new Map<string, bigint>();
  for (const code of codes) {
    const match = /^([^\d]*)(\d+)$/.exec(code);
    if (!match) continue;
    const [, prefix, digits] = match;
    const number = BigInt(digits);
    if (!series.has(prefix) || number > series.get(prefix)!) series.set(prefix, number);
  }
  const prefix = series.has("E") ? "E" : series.keys().next().value ?? "E";
  return prefix + String((series.get(prefix) ?? 0n) + 1n).padStart(2, "0");
}
