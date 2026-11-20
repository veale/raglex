import { Component, ReactNode } from "react";

type Snapshot = { segment: string; offset: number | null; top: number };

function textRange(body: Element, offset: number): Range | null {
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  let node: Node | null;
  while ((node = walker.nextNode())) {
    const length = node.textContent?.length || 0;
    if (offset < length) {
      const range = document.createRange();
      range.setStart(node, offset); range.setEnd(node, offset + 1);
      return range;
    }
    offset -= length;
  }
  return null;
}

export function captureReadingPosition(): Snapshot | null {
  const root = document.querySelector(".doc-main");
  if (!root) return null;
  const top = (document.querySelector(".app > header")?.getBoundingClientRect().bottom || 0) + 16;
  // Remember a passage, not a scroll percentage: annotations above the viewport
  // can grow by any amount without changing which sentence the reader is on.
  const body = Array.from(root.querySelectorAll(".seg[id] > .seg-body")).find((el) => {
    const rect = el.getBoundingClientRect();
    return rect.bottom > top && rect.top < window.innerHeight;
  });
  const segment = body?.closest(".seg")?.id;
  if (!body || !segment) return null;
  const rect = body.getBoundingClientRect();
  const x = Math.min(rect.right - 2, rect.left + 24);
  const y = Math.max(top, rect.top + 2);
  const doc = document as Document & {
    caretPositionFromPoint?: (x: number, y: number) => { offsetNode: Node; offset: number } | null;
    caretRangeFromPoint?: (x: number, y: number) => Range | null;
  };
  const caret = doc.caretPositionFromPoint?.(x, y);
  const legacy = caret ? null : doc.caretRangeFromPoint?.(x, y);
  const node = caret?.offsetNode || legacy?.startContainer;
  const nodeOffset = caret?.offset ?? legacy?.startOffset;
  if (node && nodeOffset != null && body.contains(node)) {
    const prefix = document.createRange();
    prefix.selectNodeContents(body); prefix.setEnd(node, nodeOffset);
    const offset = prefix.toString().length;
    const range = textRange(body, offset);
    if (range) return { segment, offset, top: range.getBoundingClientRect().top };
  }
  return { segment, offset: null, top: rect.top };
}

export function restoreReadingPosition(snapshot: Snapshot | null): void {
  if (!snapshot) return;
  const body = document.getElementById(snapshot.segment)?.querySelector(":scope > .seg-body");
  if (!body?.closest(".doc-main")) return;
  const range = snapshot.offset == null ? null : textRange(body, snapshot.offset);
  const delta = (range || body).getBoundingClientRect().top - snapshot.top;
  // Layout may already have been compensated by native browser scroll anchoring.
  if (Math.abs(delta) > 1) window.scrollBy({ top: delta, behavior: "instant" });
}

// React calls this snapshot BEFORE changing the DOM. An effect or ResizeObserver
// alone sees only the new layout and cannot recover the sentence's old position.
export class PreserveReadingPosition extends Component<{ children: ReactNode }, object, Snapshot | null> {
  getSnapshotBeforeUpdate(): Snapshot | null { return captureReadingPosition(); }
  componentDidUpdate(_props: { children: ReactNode }, _state: object, snapshot: Snapshot | null) {
    restoreReadingPosition(snapshot);
  }
  render() { return this.props.children; }
}
