import { afterEach, expect, it, vi } from "vitest";
import { watchConsolidations } from "./consolidationUpdates";
const base = "32016R0679";
const version = { stable_id: "02016R0679-20260101", as_at: "2026-01-01" };
const settle = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
afterEach(() => vi.useRealTimers());

it("announces a newly discovered readable version without navigating", async () => {
  const api = { consolidationCheck: vi.fn().mockResolvedValueOnce({ job: { job_id: "j" } }).mockResolvedValueOnce({ latest: version }),
    jobStatus: vi.fn().mockResolvedValue({ status: "done" }) };
  const found = vi.fn();
  const stop = watchConsolidations(base, api, found);
  await settle();
  expect(found).toHaveBeenCalledExactlyOnceWith(version);
  expect(api.consolidationCheck).toHaveBeenLastCalledWith(base, false);
  stop();
});

it.each(["unchanged", "failed", "recent"])("stays silent for a %s check", async (state) => {
  const api = { consolidationCheck: vi.fn().mockResolvedValue({ latest: version, ...(state !== "recent" ? { job: { job_id: "j" } } : {}) }),
    jobStatus: vi.fn().mockResolvedValue({ status: state === "failed" ? "error" : "done" }) };
  const found = vi.fn();
  const stop = watchConsolidations(base, api, found);
  await settle();
  expect(found).not.toHaveBeenCalled();
  stop();
});

it("stops polling when the reader navigates away", async () => {
  vi.useFakeTimers();
  const api = { consolidationCheck: vi.fn().mockResolvedValue({ job: { job_id: "j" } }),
    jobStatus: vi.fn().mockResolvedValue({ status: "running" }) };
  const found = vi.fn();
  const stop = watchConsolidations(base, api, found);
  await settle(); stop();
  await vi.advanceTimersByTimeAsync(10000);
  expect(api.jobStatus).toHaveBeenCalledTimes(1);
  expect(found).not.toHaveBeenCalled();
});
