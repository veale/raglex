// The RagLex reader as an MCP App: what lookup, citing_documents and search_text open
// inside the chat when the host supports MCP Apps (io.modelcontextprotocol/ui).
//
// Everything it shows comes from RagLex's own tools, called back through the host
// (app.callServerTool) — the iframe has no network access to RagLex and needs none, so
// it inherits the conversation's authorisation instead of holding a second one.
//
// Three things it does that a text reply cannot:
//  * the person reads the actual judgment, at the cited paragraph, and pages through it;
//  * a paragraph's own citers are one click away (citing_documents, anchored);
//  * "Cite" hands the model the exact quotation, pinpoint and version link of what the
//    PERSON was looking at (ui/update-model-context) — so the model quotes the passage
//    the person chose rather than paraphrasing what it last fetched.
import { StrictMode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
import {
  citation, oscolaText, paragraphs, readerUrl, sameProvision, viewFor,
  type Gap, type Json, type Para, type View,
} from "./model";
import "./app.css";

const WEB_BASE = document.querySelector<HTMLMetaElement>('meta[name="raglex-web-base"]')?.content || null;
const WINDOW = 60_000;
const app = new App({ name: "RagLex reader", version: "1.0.0" }, {}, { autoResize: true });

async function call(name: string, args: Json): Promise<Json> {
  const res = await app.callServerTool({ name, arguments: args });
  const sc = (res.structuredContent ?? null) as Json | null;
  if (res.isError || !sc) {
    const text = (res.content || []).map((c: any) => c.text).filter(Boolean).join(" ");
    throw new Error(text || `${name} failed`);
  }
  return sc;
}

function Gaps({ gaps }: { gaps?: Gap[] }) {
  if (!gaps?.length) return null;
  // The completeness contract, shown to the PERSON as well as the model: a partial
  // answer must look partial on screen too.
  return (
    <div className="gaps" role="status">
      <strong>Incomplete:</strong>
      <ul>{gaps.map((g, i) => <li key={i}>{g.reason}{g.remedy ? <span className="muted"> — {g.remedy}</span> : null}</li>)}</ul>
    </div>
  );
}

function Toolbar({ children }: { children: React.ReactNode }) {
  return <div className="toolbar">{children}</div>;
}

function FullscreenButton() {
  const modes = app.getHostContext()?.availableDisplayModes as string[] | undefined;
  if (!modes?.includes("fullscreen")) return null;
  return <button onClick={() => app.requestDisplayMode({ mode: "fullscreen" })}>Expand</button>;
}

// -- reader ---------------------------------------------------------------------------
function Reader({ id, pin, seed, onOpen }: { id: string; pin: string | null; seed: Json;
                                             onOpen: (v: View) => void }) {
  const [body, setBody] = useState<Json | null>(null);
  const [paras, setParas] = useState<Para[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [selected, setSelected] = useState<Para | null>(null);
  const [citers, setCiters] = useState<Json | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const pinRef = useRef<HTMLDivElement | null>(null);
  const title = seed.title || body?.title || id;
  const oscola = oscolaText(seed.oscola) || oscolaText(body?.oscola);

  const load = useCallback(async (offset: number) => {
    setBusy(true);
    try {
      const r = await call("get_document_body", { stable_id: id, offset, limit: WINDOW });
      const start = (r.char_range?.[0] as number) ?? offset;
      setBody(r);
      setParas((prev) => [...(offset ? prev : []), ...paragraphs(r.text || "", start, r.segments || [])]);
    } catch (e) { setErr(String((e as Error).message || e)); }
    finally { setBusy(false); }
  }, [id]);

  // Open at the pinpoint: start the first window AT the pinpointed segment when we know
  // where it is (the passage the reply quoted), so a paragraph deep in a long judgment
  // does not need three "load more" clicks to reach.
  useEffect(() => {
    const at = seed.passage?.segments?.find((s: Json) => s.focus)?.char_start ?? 0;
    setParas([]); setSelected(null); setCiters(null);
    void load(Math.max(0, at - 2000));
  }, [id, load, seed]);

  useEffect(() => { pinRef.current?.scrollIntoView({ block: "center" }); }, [paras.length]);

  const select = async (p: Para) => {
    setSelected(p); setCiters(null);
    if (!p.label) return;
    try { setCiters(await call("citing_documents", { target: id, anchor: p.label, limit: 8 })); }
    catch (e) { setCiters({ error: String((e as Error).message || e) }); }
  };
  const web = (p?: Para | null) => readerUrl(WEB_BASE, id, p?.label || pin);
  const cite = async (p: Para) => {
    await app.updateModelContext({ content: [{ type: "text", text: citation({
      oscola, title, label: p.label, text: p.text, id, hash: body?.payload_hash || seed.payload_hash, web: web(p) }) }] });
    setNote(`Passage ${p.label || ""} added to the conversation.`);
  };
  const ask = (p: Para) => app.sendMessage({ role: "user", content: [{ type: "text",
    text: `What does ${p.label || "this passage"} of ${oscola || title} decide? “${p.text.trim().slice(0, 600)}”` }] });

  const truncated = body?.truncated;
  const nextOffset = body?.window?.next_offset ?? body?.char_range?.[1];
  const startsLate = paras.length > 0 && paras[0].start > 0;

  return (
    <div className="reader">
      <header>
        <h1>{title}</h1>
        {oscola && oscola !== title ? <div className="cite">{oscola}</div> : null}
        <Toolbar>
          {web() ? <button onClick={() => app.openLink({ url: web()! })}>Open in RagLex ↗</button> : null}
          <FullscreenButton />
        </Toolbar>
      </header>
      <Gaps gaps={seed.gaps?.filter((g: Gap) => g.where !== "text_preview")} />
      {err ? <p className="err">{err}</p> : null}
      {startsLate ? <button className="more" disabled={busy} onClick={() => load(0)}>↑ From the beginning</button> : null}
      <div className="text">
        {paras.map((p) => {
          const isPin = !!pin && !!p.label && sameProvision(p.label, pin);
          return (
            <div key={`${p.start}`} ref={isPin ? pinRef : undefined}
                 className={`para${isPin ? " pin" : ""}${selected?.start === p.start ? " sel" : ""}${p.kind ? ` k-${p.kind}` : ""}`}
                 onClick={() => select(p)}>
              {p.label ? <span className="label">{p.label}</span> : null}
              {/* display only: the separating blank lines belong to the layout, not the
                  paragraph; the quotation sent by "Cite" still uses the stored text */}
              <span className="body">{(p.label && p.text.trimStart().startsWith(p.label)
                ? p.text.trimStart().slice(p.label.length) : p.text).trim()}</span>
            </div>
          );
        })}
        {busy ? <p className="muted">Loading…</p> : null}
      </div>
      {truncated && nextOffset ? (
        <button className="more" disabled={busy} onClick={() => load(nextOffset)}>
          Continue — {Math.round((100 * (body!.char_range?.[1] ?? 0)) / (body!.text_chars || 1))}% read
        </button>
      ) : null}
      {selected ? (
        <aside className="panel">
          <div className="panel-head">
            <strong>{selected.label || "Selected passage"}</strong>
            <Toolbar>
              <button onClick={() => cite(selected)}>Cite in chat</button>
              <button onClick={() => ask(selected)}>Ask about this</button>
              {web(selected) ? <button onClick={() => app.openLink({ url: web(selected)! })}>Open ↗</button> : null}
              <button onClick={() => setSelected(null)} aria-label="Close">×</button>
            </Toolbar>
          </div>
          {note ? <p className="muted">{note}</p> : null}
          {selected.label ? (
            citers?.error ? <p className="err">{citers.error}</p> :
            !citers ? <p className="muted">Finding who cites {selected.label}…</p> : (
              <>
                <p className="muted">{citers.total ?? 0} document(s) pinpoint {selected.label}{citers.is_floor ? " (a minimum)" : ""}</p>
                <CiterRows rows={citers.results || []} onOpen={onOpen} />
              </>
            )
          ) : null}
        </aside>
      ) : null}
    </div>
  );
}

function CiterRows({ rows, onOpen }: { rows: Json[]; onOpen: (v: View) => void }) {
  return (
    <ul className="rows">
      {rows.map((r) => {
        const where: string | null = r.snippet?.where || null;
        return (
          <li key={r.stable_id}>
            <a href="#" onClick={(e) => { e.preventDefault(); onOpen({ kind: "reader", id: r.stable_id, pin: where || null, seed: { title: oscolaText(r.cite) } }); }}>
              {oscolaText(r.cite) || r.stable_id}
            </a>
            <span className="muted"> {[r.court, r.date].filter(Boolean).join(" · ")}{where ? ` · at ${where}` : ""}</span>
            {r.snippet?.text ? <blockquote>{r.snippet.text}</blockquote> : null}
          </li>
        );
      })}
    </ul>
  );
}

// -- citers ----------------------------------------------------------------------------
function Citers({ seed, args, onOpen }: { seed: Json; args: Json; onOpen: (v: View) => void }) {
  const [data, setData] = useState<Json>(seed);
  const [q, setQ] = useState<Json>({ target: seed.target || args.target, anchor: args.anchor ?? seed.provision,
                                     sort: seed.sort, jurisdiction: args.jurisdiction, kind: args.kind, offset: seed.offset || 0, limit: args.limit || 20 });
  const [busy, setBusy] = useState(false);
  const refetch = async (next: Json) => {
    const merged = { ...q, ...next };
    setQ(merged); setBusy(true);
    try { setData(await call("citing_documents", Object.fromEntries(Object.entries(merged).filter(([, v]) => v != null && v !== "")))); }
    finally { setBusy(false); }
  };
  const juris: Json[] = data.facets?.jurisdiction || [];
  return (
    <div className="citers">
      <header>
        <h1>Citing {oscolaText(data.oscola) || data.title || data.target}{data.provision ? ` — ${data.provision}` : ""}</h1>
        <div className="muted">{data.total} document(s){data.is_floor ? " — a minimum: only citations pinpointing the provision count" : ""}</div>
      </header>
      <Gaps gaps={data.gaps} />
      <div className="chips">
        <button className={!q.jurisdiction ? "on" : ""} onClick={() => refetch({ jurisdiction: null, offset: 0 })}>All</button>
        {juris.slice(0, 10).map((f) => (
          <button key={f.jurisdiction} className={q.jurisdiction === f.jurisdiction ? "on" : ""}
                  onClick={() => refetch({ jurisdiction: f.jurisdiction, offset: 0 })}>{f.jurisdiction} <span className="muted">{f.documents}</span></button>
        ))}
        <select value={q.sort || "pagerank"} onChange={(e) => refetch({ sort: e.target.value, offset: 0 })}>
          {Object.entries(data.sorts || { pagerank: "most authoritative" }).map(([k, v]) => <option key={k} value={k}>{String(v)}</option>)}
        </select>
      </div>
      {busy ? <p className="muted">Loading…</p> : <CiterRows rows={data.results || []} onOpen={onOpen} />}
      <div className="pager">
        {q.offset > 0 ? <button onClick={() => refetch({ offset: Math.max(0, q.offset - q.limit) })}>← Previous</button> : null}
        {data.has_more ? <button onClick={() => refetch({ offset: q.offset + q.limit })}>Next →</button> : null}
      </div>
    </div>
  );
}

// -- full-text results ------------------------------------------------------------------
function Results({ seed, args, onOpen }: { seed: Json; args: Json; onOpen: (v: View) => void }) {
  const [data, setData] = useState<Json>(seed);
  const [filter, setFilter] = useState<Json>({});
  const [busy, setBusy] = useState(false);
  const refetch = async (next: Json) => {
    const f = { ...filter, ...next };
    setFilter(f); setBusy(true);
    try { setData(await call("search_text", Object.fromEntries(Object.entries({ ...args, query: seed.query, ...f }).filter(([, v]) => v != null)))); }
    finally { setBusy(false); }
  };
  const facets: Json = data.facets || {};
  return (
    <div className="results">
      <header>
        <h1>{seed.query}</h1>
        <div className="muted">{data.total}{data.truncated ? "+" : ""} document(s){data.exact ? " · literal match" : " · stemmed"}</div>
      </header>
      <Gaps gaps={data.gaps} />
      {(["jurisdiction", "court", "doc_type"] as const).map((k) => facets[k] ? (
        <div className="chips" key={k}>
          {Object.entries(facets[k] as Record<string, number>).map(([label, n]) => (
            <button key={label} className={filter[k] === label ? "on" : ""}
                    onClick={() => refetch({ [k]: filter[k] === label ? null : label })}>{label} <span className="muted">{n}</span></button>
          ))}
        </div>) : null)}
      {busy ? <p className="muted">Loading…</p> : (
        <ul className="rows">
          {(data.items || []).map((it: Json) => (
            <li key={it.id}>
              <a href="#" onClick={(e) => { e.preventDefault(); onOpen({ kind: "reader", id: it.id, pin: it.passages?.[0]?.at || null, seed: { title: it.title } }); }}>
                {it.citation || it.title || it.id}
              </a>
              <span className="muted"> {[it.court, it.date].filter(Boolean).join(" · ")}{it.passage_count ? ` · ${it.passage_count} passage(s)` : ""}</span>
              {(it.passages || []).map((p: Json, i: number) => (
                <blockquote key={i} onClick={() => onOpen({ kind: "reader", id: it.id, pin: p.at || null, seed: { title: it.title } })}>
                  {p.at ? <span className="label">{p.at}</span> : null}{p.text}
                </blockquote>
              ))}
            </li>
          ))}
        </ul>
      )}
      {data.commonly_cited?.length ? (
        <section className="common">
          <h2>Commonly cited by these documents</h2>
          <ul>{data.commonly_cited.map((c: Json) => (
            <li key={c.id}><a href="#" onClick={(e) => { e.preventDefault(); onOpen({ kind: "reader", id: c.id, pin: null, seed: { title: c.title } }); }}>{c.title || c.id}</a> <span className="muted">by {c.by}</span></li>
          ))}</ul>
        </section>
      ) : null}
    </div>
  );
}

// -- shell -------------------------------------------------------------------------------
function Root() {
  const [input, setInput] = useState<Json>({});
  const [result, setResult] = useState<Json | null>(null);
  const [stack, setStack] = useState<View[]>([]);
  useEffect(() => {
    app.ontoolinput = (p) => setInput((p.arguments || {}) as Json);
    app.ontoolresult = (p) => setResult(((p as Json).structuredContent ?? null) as Json | null);
    app.onhostcontextchanged = (ctx) => {
      if (ctx.theme) applyDocumentTheme(ctx.theme);
      if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    };
    app.connect().then(() => {
      const ctx = app.getHostContext();
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    }).catch(() => undefined);
  }, []);
  const first = useMemo(() => viewFor(result, input), [result, input]);
  const view = stack[stack.length - 1] || first;
  const open = (v: View) => setStack((s) => [...s, v]);
  return (
    <main>
      {stack.length ? <button className="back" onClick={() => setStack((s) => s.slice(0, -1))}>← Back</button> : null}
      {view.kind === "reader" ? <Reader key={`${view.id}|${view.pin}`} id={view.id} pin={view.pin} seed={view.seed} onOpen={open} /> :
       view.kind === "citers" ? <Citers seed={view.seed} args={view.args} onOpen={open} /> :
       view.kind === "results" ? <Results seed={view.seed} args={view.args} onOpen={open} /> :
       <p className="muted">{view.message}</p>}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><Root /></StrictMode>);
