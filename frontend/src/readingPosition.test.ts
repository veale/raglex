import { afterEach, expect, it, vi } from "vitest";
import { captureReadingPosition, restoreReadingPosition } from "./readingPosition";

afterEach(() => vi.unstubAllGlobals());

function setup() {
  let top = 200;
  const root = { querySelectorAll: () => [body] };
  const segment = { id: "seg-article-6", querySelector: () => body };
  const body = {
    getBoundingClientRect: () => ({ top, bottom: top + 1000, left: 100, right: 700 }),
    closest: (selector: string) => selector === ".seg" ? segment : root,
    contains: () => true,
  };
  const doc = {
    querySelector: (selector: string) => selector === ".doc-main" ? root
      : { getBoundingClientRect: () => ({ bottom: 60 }) },
    getElementById: () => segment,
  };
  const scrollBy = vi.fn(({ top: delta }: { top: number }) => { top -= delta; });
  vi.stubGlobal("document", doc);
  vi.stubGlobal("window", { innerHeight: 800, scrollBy });
  return { doc, scrollBy, setTop: (value: number) => { top = value; } };
}

it("keeps the current passage in place when citations above it expand", () => {
  const ui = setup();
  const snapshot = captureReadingPosition();
  ui.setTop(430);
  restoreReadingPosition(snapshot);
  expect(ui.scrollBy).toHaveBeenCalledWith({ top: 230, behavior: "instant" });
  restoreReadingPosition(snapshot);
  expect(ui.scrollBy).toHaveBeenCalledTimes(1);
});

it("does not double-adjust a browser that already anchored the passage", () => {
  const ui = setup();
  restoreReadingPosition(captureReadingPosition());
  expect(ui.scrollBy).not.toHaveBeenCalled();
});

it("tracks the visible text character even when wrapping changes within a paragraph", () => {
  const ui = setup();
  const node = { textContent: "The current sentence in a long paragraph" };
  let charTop = 300;
  Object.assign(ui.doc, {
    caretPositionFromPoint: () => ({ offsetNode: node, offset: 5 }),
    createTreeWalker: () => { let first = true; return { nextNode: () => { const n = first ? node : null; first = false; return n; } }; },
    createRange: () => ({ selectNodeContents() {}, setStart() {}, setEnd() {}, toString: () => "12345",
      getBoundingClientRect: () => ({ top: charTop }) }),
  });
  vi.stubGlobal("NodeFilter", { SHOW_TEXT: 4 });
  const snapshot = captureReadingPosition();
  expect(snapshot?.offset).toBe(5);
  charTop = 380;
  restoreReadingPosition(snapshot);
  expect(ui.scrollBy).toHaveBeenCalledWith({ top: 80, behavior: "instant" });
});
