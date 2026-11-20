const _ANCHOR_TYPE: Record<string, string> = {
  article: "art", art: "art", recital: "rec", rec: "rec", section: "s", sec: "s", s: "s",
  schedule: "sch", sch: "sch", paragraph: "para", para: "para", regulation: "reg", reg: "reg",
  rule: "rule", point: "pt", pt: "pt", annex: "annex",
};
export function anchorKey(text: string): string | null {
  const t = (text || "").trim().toLowerCase().replace(/^[[(]/, "");
  const roman = (value: string) => {
    if (/^\d+$/.test(value)) return value;
    const vals: Record<string, number> = { i: 1, v: 5, x: 10, l: 50, c: 100 };
    const chars = value.toLowerCase().split("");
    return String(chars.reduce((sum, char, i) =>
      sum + (chars.slice(i + 1).some((later) => vals[later] > vals[char])
        ? -vals[char] : vals[char]), 0));
  };
  const reversed = /^(?:point|pt)\.?\s*(\d+[a-z]?)\s+of\s+annexe?\.?\s+([ivxlc]+|\d+)\b/i.exec(t);
  if (reversed) return `annex:${roman(reversed[2])}:pt:${reversed[1]}`;
  const annex = /^annexe?\.?\s+([ivxlc]+|\d+)(?![a-z0-9])(?:\s*,?\s*(?:point|pt)\.?\s*(\d+[a-z]?))?/i.exec(t);
  if (annex) return `annex:${roman(annex[1])}${annex[2] ? `:pt:${annex[2]}` : ""}`;
  // Multi-level numbers are real citation units: "paragraph 3.19" of a code of
  // practice, "r 3.1" of the rules. Stopping at the first dot folded every paragraph of
  // a chapter onto its chapter number. Must stay identical to the server's _anchor_key.
  const m = /^([a-z]+)?\.?\s*(\d+(?:\.\d+)*[a-z]?)/.exec(t);
  if (!m || !m[2]) return null;
  const typ = m[1] ? _ANCHOR_TYPE[m[1]] : "";
  return typ ? `${typ}:${m[2]}` : m[2];
}


export function matchSegIndex(segs: { label: string }[], anchor?: string): number {
  if (!anchor || !segs?.length) return -1;
  const norm = (s: string) => s.toLowerCase().replace(/\s+/g, " ").trim();
  const exact = segs.findIndex((s) => norm(s.label) === norm(anchor));
  if (exact >= 0) return exact;
  const key = anchorKey(anchor);
  if (!key) return -1;
  const bare = key.replace(/^para:/, "");
  return segs.findIndex((s) => {
    const candidate = anchorKey(s.label);
    return candidate === key || (/^\d+(?:\.\d+)*[a-z]?$/.test(bare)
      && candidate === bare);
  });
}

// Late citation panels, status banners and fonts can move an already-found article.
// Follow layout changes until the reader scrolls, then surrender immediately to deliberate scrolling.
export function keepPinpointVisible(el: HTMLElement): () => void {
  let frame = 0;
  const align = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      if (el.isConnected) el.scrollIntoView({ block: "start", behavior: "instant" });
    });
  };
  const observer = new ResizeObserver(align);
  observer.observe(document.body);
  document.fonts?.ready.then(() => { if (active) align(); });
  let active = true;
  const stop = () => {
    active = false;
    observer.disconnect(); cancelAnimationFrame(frame);
    gestures.forEach((name) => window.removeEventListener(name, stop));
  };
  const gestures = ["wheel", "touchstart", "pointerdown", "keydown"];
  gestures.forEach((name) => window.addEventListener(name, stop, { passive: true }));
  align();
  return stop;
}
