// Pure logic for the RagLex MCP App (the reader rendered inside a chat). Kept apart
// from the React view so the parts that decide WHAT the person sees — which view a
// tool result opens, how a text window splits into citable paragraphs, what a
// citation sent to the model says — are tested without a host.

export type Gap = { where: string; reason: string; remedy?: string };
export type Segment = { label: string; char_start: number; char_end: number; kind?: string; level?: number };
export type Json = Record<string, any>;

export type View =
  | { kind: "reader"; id: string; pin: string | null; seed: Json }
  | { kind: "citers"; seed: Json; args: Json }
  | { kind: "results"; seed: Json; args: Json }
  | { kind: "empty"; message: string };

/** Which view a tool result opens. The host tells the app the RESULT, not the tool's
 *  name, so the view is chosen from the reply's shape — each tool's reply has one key
 *  no other has. A reply the app does not recognise says so rather than rendering a
 *  half-understood object as though it were a document. */
export function viewFor(result: Json | null | undefined, input: Json = {}): View {
  if (!result) return { kind: "empty", message: "Waiting for RagLex…" };
  if (result.error && !result.held) return { kind: "empty", message: String(result.error) };
  if (Array.isArray(result.items) && "exact" in result)
    return { kind: "results", seed: result, args: input };
  if (Array.isArray(result.results) && "how_to_browse" in result)
    return { kind: "citers", seed: result, args: input };
  const id = result.stable_id || result.read_target?.stable_id;
  if (id && result.held !== false)
    return { kind: "reader", id, pin: singlePin(result.pincite ?? input.pincite ?? input.label), seed: result };
  if (result.held === false)
    return { kind: "empty", message: "Not held in RagLex" + (result.external_links?.length ? " — external copies are listed in the reply." : ".") };
  return { kind: "empty", message: "This reply has no document to show." };
}

/** One provision to open at, or null. The SDK may hand over "[2]" as the list [2]. */
export function singlePin(v: unknown): string | null {
  if (Array.isArray(v)) v = v.length === 1 ? v[0] : null;
  if (typeof v === "number") return String(v);
  return typeof v === "string" && v.trim() ? v.trim() : null;
}

export type Para = { label: string; start: number; end: number; text: string; kind?: string; level?: number };

/** Split a text WINDOW into its segments. Offsets are absolute in the document, the
 *  window starts at ``windowStart``, and a segment straddling the window edge is cut to
 *  what the window holds (the next window carries the rest). Text between segments —
 *  headers, unlabelled lines — is kept as its own unlabelled block, never dropped. */
export function paragraphs(text: string, windowStart: number, segs: Segment[]): Para[] {
  const end = windowStart + text.length;
  const out: Para[] = [];
  let at = windowStart;
  const ordered = [...segs].filter((s) => s.char_end > windowStart && s.char_start < end)
    .sort((a, b) => a.char_start - b.char_start);
  for (const s of ordered) {
    const from = Math.max(s.char_start, windowStart);
    const to = Math.min(s.char_end, end);
    if (from > at) push(out, "", at, from, text, windowStart);
    if (to > Math.max(from, at)) {
      out.push({ label: s.label, start: Math.max(from, at), end: to, kind: s.kind, level: s.level,
                 text: text.slice(Math.max(from, at) - windowStart, to - windowStart) });
      at = to;
    }
  }
  if (at < end) push(out, "", at, end, text, windowStart);
  return out;
}

function push(out: Para[], label: string, start: number, end: number, text: string, w: number) {
  const body = text.slice(start - w, end - w);
  if (body.trim()) out.push({ label, start, end, text: body });
}

/** The same pinpoint matching the web reader uses, reduced to what labels here need:
 *  "[42]", "42.", "para 42" and "42" are one paragraph; "Article 6" and "art. 6" one
 *  article. */
export function sameProvision(label: string, pin: string): boolean {
  const key = (s: string) => {
    const t = s.trim().toLowerCase().replace(/^[[(]/, "").replace(/[\])]$/, "");
    const m = /^(?:(article|art|section|sec|s|recital|rec|para|paragraph|rule|r|regulation|reg)\.?\s*)?(\d+(?:\.\d+)*[a-z]?)/.exec(t);
    if (!m) return t;
    const unit = ({ art: "article", sec: "section", s: "section", rec: "recital", paragraph: "para",
                    r: "rule", reg: "regulation" } as Record<string, string>)[m[1] || ""] ?? m[1] ?? "";
    return `${unit === "para" ? "" : unit}:${m[2]}`;
  };
  return key(label) === key(pin);
}

/** The text sent to the model when the person clicks "Cite": the quotation, its
 *  pinpoint, and the payload-pinned link — so the model quotes exactly what the person
 *  was looking at, and anyone can later check it against that version. */
export function citation(p: { oscola?: string | null; title?: string | null; label: string;
                              text: string; id: string; hash?: string | null; web?: string | null }): string {
  const where = p.label ? ` at ${p.label}` : "";
  const head = `${p.oscola || p.title || p.id}${where}`;
  // The pinpoint is already in the reference ("at [7]"); a quotation that opens with
  // the paragraph number again would put words in the court's mouth that it never wrote.
  let body = p.text.trim();
  if (p.label && body.startsWith(p.label)) body = body.slice(p.label.length).trim();
  const quote = body.replace(/\s+/g, " ");
  const lines = [`The person selected this passage in the RagLex reader:`, ``, `${head}:`, `“${quote}”`];
  if (p.hash) lines.push(``, `Exact version: raglex://version/${p.hash}/${p.id}`);
  if (p.web) lines.push(`Open in RagLex: ${p.web}`);
  return lines.join("\n");
}

/** A reader link for a document and pinpoint, matching mcp_ext/web.py: id raw (the
 *  reader's hash parser keeps slashes), pinpoint percent-encoded (never slugged — the
 *  slug of "Article 15" does not parse back). */
export function readerUrl(base: string | null, id: string, pin?: string | null): string | null {
  if (!base) return null;
  return `${base.replace(/\/$/, "")}/#/article/${id}` + (pin ? `/section/${encodeURIComponent(pin)}` : "");
}

export function oscolaText(o: unknown): string | null {
  if (!o) return null;
  if (typeof o === "string") return o;
  if (typeof o === "object" && o && "text" in o) return String((o as Json).text);
  return null;
}
