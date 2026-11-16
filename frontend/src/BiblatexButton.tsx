import { useEffect, useState } from "react";
import { api } from "./api";

export function BiblatexButton({ id }: { id: string }) {
  const [entry, setEntry] = useState<Awaited<ReturnType<typeof api.documentBiblatex>> | null>(null);
  const [status, setStatus] = useState("");
  useEffect(() => {
    let active = true;
    api.documentBiblatex(id).then((value) => { if (active) setEntry(value); }).catch(() => {});
    return () => { active = false; };
  }, [id]);
  if (!entry?.supported) return null;
  async function copy() {
    try {
      await navigator.clipboard.writeText(entry!.bibtex!);
      setStatus("Copied BibTeX");
    } catch {
      setStatus("Clipboard access was blocked. Try again after allowing clipboard access.");
    }
  }
  return <div style={{ display: "inline-flex", flexDirection: "column", gap: 4, maxWidth: 320 }}>
    <button type="button" disabled={!entry.bibtex} onClick={copy}
      title="Copy a bibliography entry for biblatex-oscola">Copy BibTeX</button>
    {(entry.error || entry.warnings?.length) && <small className="muted">{entry.error || entry.warnings?.join(" ")}</small>}
    {status && <small role="status">{status}</small>}
  </div>;
}
