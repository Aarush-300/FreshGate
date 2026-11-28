import type { Claim, Source } from "./types";

type BriefLine = { text: string; source: Source; number: number };

export function buildTopicBrief(claim: Claim) {
  const keywords = new Set(claim.text.toLowerCase().match(/[\p{L}\d-]{3,}/gu) ?? []);
  const relevance = (text: string) => {
    const words = new Set(text.toLowerCase().match(/[\p{L}\d-]+/gu));
    return [...keywords].filter(word => words.has(word)).length;
  };
  const excerpts = (claim.sources ?? []).map((source, index) => {
    const snippet = (source.snippet ?? "").replace(/\s+/g, " ").trim();
    const lines = snippet.split(/(?<=[.!?])\s+(?=[\p{Lu}\d“"])/u)
      .filter(text => text.length > 0)
      .map(text => ({ text, source, number: index + 1 }))
      .sort((a, b) => relevance(b.text) - relevance(a.text));
    return { lines, published: Date.parse(source.published ?? "") };
  });

  const latest = excerpts.filter(item => item.lines.length && Number.isFinite(item.published))
    .sort((a, b) => b.published - a.published)[0]?.lines[0];
  const summary: BriefLine[] = [];
  const seen = new Set<string>();
  const key = (text: string) => text.toLowerCase().replace(/[\s.!?]+$/u, "");
  if (latest) seen.add(key(latest.text));
  // Take one sentence per source before drawing another from the same excerpt.
  for (let depth = 0; excerpts.some(item => item.lines.length > depth); depth++) {
    for (const { lines } of excerpts) {
      const line = lines[depth];
      if (!line || seen.has(key(line.text))) continue;
      seen.add(key(line.text));
      summary.push(line);
      if (summary.length === 6) return { summary, latest };
    }
  }
  if (!summary.length && latest) summary.push(latest);
  return { summary, latest };
}
