import { afterEach, describe, expect, it, vi } from "vitest";
import { keepPinpointVisible, matchSegIndex } from "./readerNavigation";

describe("provision navigation", () => {
  const segs = ["Recital 6", "Article 60", "Article 6 Liability", "Article 6a", "Recital 60", "Article 16"]
    .map((label) => ({ label }));
  it("matches article and recital numbers exactly, including abbreviations", () => {
    expect(matchSegIndex(segs, "art. 6")).toBe(2);
    expect(matchSegIndex(segs, "rec 6")).toBe(0);
    expect(matchSegIndex(segs, "Article 6a")).toBe(3);
    expect(matchSegIndex(segs, "Article 1")).toBe(-1);
    expect(matchSegIndex(segs, "Recital 1")).toBe(-1);
  });
  it("maps subprovisions to their containing article and handles judgment paragraphs", () => {
    expect(matchSegIndex(segs, "Article 6(2)(a)")).toBe(2);
    expect(matchSegIndex([{ label: "80." }, { label: "800." }], "para 80")).toBe(0);
    expect(matchSegIndex([{ label: "800." }], "para 80")).toBe(-1);
  });
  it("preserves annex points and decimal paragraph numbers", () => {
    const annexes = ["Annex II point 3", "Annex II point 30", "paragraph 3.19"].map((label) => ({ label }));
    expect(matchSegIndex(annexes, "point 3 of Annex II")).toBe(0);
    expect(matchSegIndex(annexes, "paragraph 3.1")).toBe(-1);
  });
});

it("does not confuse a parenthesised subprovision with a different article", () => {
  expect(matchSegIndex([{ label: "Article 60" }, { label: "Article 6" }], "Article 6(0)")).toBe(1);
});


afterEach(() => vi.unstubAllGlobals());

it("keeps a late-loading pinpoint visible and stops when the reader takes control", async () => {
  const frames = new Map<number, FrameRequestCallback>();
  let seq = 0;
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.set(++seq, callback); return seq;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => frames.delete(id));
  const win = new EventTarget();
  vi.stubGlobal("window", win);
  vi.stubGlobal("document", { body: {}, fonts: { ready: Promise.resolve() } });
  let resized = () => {};
  const disconnected = vi.fn();
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: () => void) { resized = callback; }
    observe() {}
    disconnect() { disconnected(); }
  });
  const el = { isConnected: true, scrollIntoView: vi.fn() };
  const flush = () => {
    const pending = [...frames.values()]; frames.clear(); pending.forEach((cb) => cb(0));
  };
  const stop = keepPinpointVisible(el as unknown as HTMLElement);
  await Promise.resolve(); flush();
  expect(el.scrollIntoView).toHaveBeenCalledTimes(1);
  resized(); flush();
  expect(el.scrollIntoView).toHaveBeenCalledTimes(2);
  resized();
  win.dispatchEvent(new Event("wheel")); flush();
  expect(disconnected).toHaveBeenCalled();
  expect(el.scrollIntoView).toHaveBeenCalledTimes(2);
  stop();
});
