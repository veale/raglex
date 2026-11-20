export type ConsolidatedVersion = { stable_id: string; as_at: string };
type Check = { latest?: ConsolidatedVersion | null; job?: { job_id?: string } };
type Client = {
  consolidationCheck: (id: string, start?: boolean) => Promise<Check>;
  jobStatus: (id: string) => Promise<{ status: string; result?: { error?: string } }>;
};

export function watchConsolidations(id: string, client: Client,
  onVersion: (version: ConsolidatedVersion) => void): () => void {
  let live = true;
  let timer: ReturnType<typeof setTimeout>;
  const run = async () => {
    try {
      const initial = await client.consolidationCheck(id);
      if (!live || !initial.job?.job_id) return;
      const poll = async () => {
        try {
          const job = await client.jobStatus(initial.job!.job_id!);
          if (!live) return;
          if (job.status === "running" || job.status === "queued") {
            timer = setTimeout(poll, 2500); return;
          }
          if (job.status !== "done" || job.result?.error) return;
          const result = await client.consolidationCheck(id, false);
          if (live && result.latest && result.latest.stable_id !== id
              && result.latest.as_at > (initial.latest?.as_at || ""))
            onVersion(result.latest);
        } catch { /* Jobs retains failures; the current text stays readable. */ }
      };
      await poll();
    } catch { /* A publisher/check failure must not block reading. */ }
  };
  void run();
  return () => { live = false; clearTimeout(timer); };
}
