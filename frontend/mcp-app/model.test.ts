import { describe, expect, it } from "vitest";
import { citation, paragraphs, readerUrl, sameProvision, singlePin, viewFor } from "./model";

describe("viewFor", () => {
  it("opens a lookup reply as the reader at its pinpoint", () => {
    const v = viewFor({ held: true, stable_id: "ewhc/admin/2016/2768", pincite: "[2]" });
    expect(v).toMatchObject({ kind: "reader", id: "ewhc/admin/2016/2768", pin: "[2]" });
  });
  it("reads a pincite the SDK turned into a one-item list", () => {
    expect(viewFor({ held: true, stable_id: "a" }, { pincite: [42] })).toMatchObject({ pin: "42" });
  });
  it("tells citer lists and search results apart by their own keys", () => {
    expect(viewFor({ results: [], how_to_browse: [] }).kind).toBe("citers");
    expect(viewFor({ items: [], exact: true }).kind).toBe("results");
  });
  it("never renders an unheld authority as an empty document", () => {
    expect(viewFor({ held: false, citation: "x", external_links: [{}] })).toMatchObject({ kind: "empty" });
  });
  it("shows a refused request as the error, not as a blank reader", () => {
    expect(viewFor({ error: "unknown view" })).toEqual({ kind: "empty", message: "unknown view" });
  });
});

describe("paragraphs", () => {
  const text = "HEAD\n[1] One.\n[2] Two.\n";
  const segs = [{ label: "[1]", char_start: 5, char_end: 14 }, { label: "[2]", char_start: 14, char_end: 23 }];
  it("splits a window into labelled paragraphs and keeps unlabelled text", () => {
    const ps = paragraphs(text, 0, segs);
    expect(ps.map((p) => p.label)).toEqual(["", "[1]", "[2]"]);
    expect(ps[0].text).toBe("HEAD\n");
    expect(ps[2].text).toBe("[2] Two.\n");
  });
  it("uses absolute offsets for a window that starts mid-document", () => {
    const ps = paragraphs(text.slice(14), 14, segs);
    expect(ps).toHaveLength(1);
    expect(ps[0]).toMatchObject({ label: "[2]", start: 14, end: 23 });
  });
  it("cuts a segment that straddles the window edge to what the window holds", () => {
    const ps = paragraphs(text.slice(0, 18), 0, segs);
    expect(ps[ps.length - 1]).toMatchObject({ label: "[2]", end: 18, text: "[2] " });
  });
});

describe("sameProvision", () => {
  it.each([["[42]", "42"], ["42.", "para 42"], ["Article 6", "art. 6"], ["Article 6", "Article 6(2)"], ["s. 13", "section 13"]])(
    "%s ≡ %s", (a, b) => expect(sameProvision(a, b)).toBe(true));
  it("does not fold paragraph 80 onto 800", () => expect(sameProvision("800.", "80")).toBe(false));
  it("does not fold a recital onto the article of the same number", () =>
    expect(sameProvision("Recital 6", "Article 6")).toBe(false));
});

describe("citation", () => {
  it("does not repeat the paragraph number inside the quotation", () => {
    expect(citation({ label: "[7]", text: "[7] The duty.", id: "x" })).toContain("“The duty.”");
  });
  it("carries the quotation, pinpoint and the version it came from", () => {
    const t = citation({ oscola: "A v B [2016] EWHC 2768 (Admin)", label: "[2]", text: " Second\n  para. ",
                         id: "ewhc/admin/2016/2768", hash: "abc", web: "https://x/#/article/ewhc/admin/2016/2768" });
    expect(t).toContain("A v B [2016] EWHC 2768 (Admin) at [2]:");
    expect(t).toContain("“Second para.”");
    expect(t).toContain("raglex://version/abc/ewhc/admin/2016/2768");
  });
});

describe("readerUrl", () => {
  it("matches the server's link: raw id, percent-encoded pinpoint", () => {
    expect(readerUrl("https://r.org/", "ukpga/2018/12", "s. 45")).toBe("https://r.org/#/article/ukpga/2018/12/section/s.%2045");
    expect(readerUrl(null, "x")).toBeNull();
  });
  it("singlePin rejects a selection of several", () => expect(singlePin(["1", "2"])).toBeNull());
});
