import { describe, expect, it } from "vitest";
import { encodeQrMatrix, encodeQrSvgData, renderQrSvg } from "./qrSvg";

describe("qrSvg", () => {
  it("renders valid inline <svg> with zero http://, https://, or data: URIs", () => {
    const url = "https://115.com/scan/dg-1234567890abcdef1234567890abcdef";
    const svg = renderQrSvg(url);

    expect(svg.startsWith("<svg ")).toBe(true);
    expect(svg.endsWith("</svg>")).toBe(true);
    expect(svg).toContain("viewBox=");
    expect(svg).toContain("<path ");
    expect(svg.toLowerCase()).not.toContain("http://");
    expect(svg.toLowerCase()).not.toContain("https://");
    expect(svg.toLowerCase()).not.toContain("data:");
  });

  it("produces standard finder patterns and dark module for version 1 and version 7+", () => {
    // Short text -> Version 1 (21x21)
    const m1 = encodeQrMatrix("HELLO");
    expect(m1.version).toBe(1);
    expect(m1.size).toBe(21);
    // Top-left finder outer border (0,0..6) must be dark
    for (let i = 0; i < 7; i++) {
      expect(m1.modules[0][i]).toBe(true);
      expect(m1.modules[6][i]).toBe(true);
      expect(m1.modules[i][0]).toBe(true);
      expect(m1.modules[i][6]).toBe(true);
    }
    // Top-left finder center 3x3 (2..4, 2..4) must be dark
    expect(m1.modules[3][3]).toBe(true);
    // Separator around top-left finder must be light
    for (let i = 0; i < 8; i++) {
      expect(m1.modules[7][i]).toBe(false);
      expect(m1.modules[i][7]).toBe(false);
    }
    // Fixed dark module at (4*v + 9, 8)
    expect(m1.modules[4 * m1.version + 9][8]).toBe(true);

    // Longer text (> 106 bytes) -> Version 7+ (requires version info bits)
    const longUrl = "https://115.com/scan/dg-" + "a".repeat(120);
    const mLong = encodeQrMatrix(longUrl);
    expect(mLong.version).toBeGreaterThanOrEqual(7);
    expect(mLong.size).toBe(17 + 4 * mLong.version);
    expect(mLong.modules[4 * mLong.version + 9][8]).toBe(true);
  });

  it("supports UTF-8 byte payloads up to v10 capacity and rejects empty or oversized input", () => {
    const data = encodeQrSvgData("https://115.com/scan/dg-測試");
    expect(data.viewBox).toMatch(/^0 0 \d+ \d+$/);
    expect(data.pathD.length).toBeGreaterThan(0);

    expect(() => renderQrSvg("")).toThrow();
    expect(() => renderQrSvg("x".repeat(300))).toThrow();
  });
});
