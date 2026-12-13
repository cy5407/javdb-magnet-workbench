import { describe, expect, it } from "vitest";
import {
  MAX_ED2K_FILE_SIZE,
  MAX_ED2K_URI_LEN,
  isValidEd2kUri,
  parseEd2kKey,
  parseEd2kUri,
  parseMixedLinks,
} from "./ed2k";
import { parseMagnetBatch } from "./scraper";

const MD4_A = "0123456789abcdef0123456789ABCDEF";
const MD4_B = "fedcba9876543210fedcba9876543210";

describe("parseEd2kUri / isValidEd2kUri / parseEd2kKey", () => {
  it("parses a standard ed2k file URI and decodes filename", () => {
    const uri = `ed2k://|file|My%20Movie%20HD.mp4|1234567890|${MD4_A}|/`;
    expect(isValidEd2kUri(uri)).toBe(true);
    const parsed = parseEd2kUri(uri);
    expect(parsed).toEqual({
      name: "My Movie HD.mp4",
      sizeBytes: 1234567890,
      md4: MD4_A.toLowerCase(),
      key: `ed2k:${MD4_A.toLowerCase()}:1234567890`,
    });
    expect(parseEd2kKey(uri)).toBe(`ed2k:${MD4_A.toLowerCase()}:1234567890`);
  });

  it("handles optional trailing segments and case-insensitive prefix", () => {
    const uri = `ED2K://|FILE|Video.mkv|4096|${MD4_A}|h=ABCDEF123456|p=1234|/`;
    expect(isValidEd2kUri(uri)).toBe(true);
    expect(parseEd2kKey(uri)).toBe(`ed2k:${MD4_A.toLowerCase()}:4096`);
  });

  it("normalizes leading zeros in filesize to the same dedupe key", () => {
    const withZeros = `ed2k://|file|a.mp4|00123|${MD4_A}|/`;
    const canonical = `ed2k://|file|b.mp4|123|${MD4_A.toLowerCase()}|h=XYZ|/`;
    expect(parseEd2kKey(withZeros)).toBe(`ed2k:${MD4_A.toLowerCase()}:123`);
    expect(parseEd2kKey(canonical)).toBe(`ed2k:${MD4_A.toLowerCase()}:123`);
    expect(parseEd2kKey(withZeros)).toBe(parseEd2kKey(canonical));
  });

  it("safely falls back to raw filename when decodeURIComponent encounters invalid %", () => {
    const uri = `ed2k://|file|100%_HD.mp4|2048|${MD4_A}|/`;
    expect(() => parseEd2kUri(uri)).not.toThrow();
    const parsed = parseEd2kUri(uri);
    expect(parsed).not.toBeNull();
    expect(parsed!.name).toBe("100%_HD.mp4");
  });

  it("accepts MAX_ED2K_FILE_SIZE (Number.MAX_SAFE_INTEGER) and rejects > MAX_SAFE_INTEGER", () => {
    expect(MAX_ED2K_FILE_SIZE).toBe(Number.MAX_SAFE_INTEGER);
    const maxUri = `ed2k://|file|big.bin|${Number.MAX_SAFE_INTEGER}|${MD4_A}|/`;
    expect(isValidEd2kUri(maxUri)).toBe(true);
    expect(parseEd2kUri(maxUri)!.sizeBytes).toBe(Number.MAX_SAFE_INTEGER);

    const overflowUri = `ed2k://|file|too_big.bin|9007199254740992|${MD4_A}|/`;
    expect(isValidEd2kUri(overflowUri)).toBe(false);
    expect(parseEd2kKey(overflowUri)).toBeNull();

    const hugeUri = `ed2k://|file|huge.bin|999999999999999999999999|${MD4_A}|/`;
    expect(isValidEd2kUri(hugeUri)).toBe(false);
  });

  it("rejects zero/negative/non-digit filesize, bad md4, empty filename, CR/LF, and > 4096 chars", () => {
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|0|${MD4_A}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|-5|${MD4_A}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|12a|${MD4_A}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file||123|${MD4_A}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|123|shortmd4|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|123|${"g".repeat(32)}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a.mp4|123|${MD4_A}`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|server|1.2.3.4|4661|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a\nb.mp4|123|${MD4_A}|/`)).toBe(false);
    expect(isValidEd2kUri(`ed2k://|file|a\rb.mp4|123|${MD4_A}|/`)).toBe(false);

    const overLenName = "a".repeat(MAX_ED2K_URI_LEN);
    expect(isValidEd2kUri(`ed2k://|file|${overLenName}|123|${MD4_A}|/`)).toBe(false);
  });

  it("enforces MAX_ED2K_URI_LEN in UTF-8 bytes for CJK and emoji filenames (matching Python)", () => {
    const templatePrefix = "ed2k://|file|";
    const templateSuffix = `|123|${MD4_A}|/`;
    const overheadBytes = new TextEncoder().encode(templatePrefix + templateSuffix).length;
    const budgetBytes = MAX_ED2K_URI_LEN - overheadBytes;

    // 3-byte CJK character "白": floor(budgetBytes / 3) * 3 bytes + ASCII padding to exact 4096 bytes
    const cjkCount = Math.floor(budgetBytes / 3);
    const padBytes = budgetBytes - cjkCount * 3;
    const exactName = "白".repeat(cjkCount) + "a".repeat(padBytes);
    const exactUri = `${templatePrefix}${exactName}${templateSuffix}`;
    expect(new TextEncoder().encode(exactUri).length).toBe(MAX_ED2K_URI_LEN);
    expect(exactUri.length).toBeLessThan(MAX_ED2K_URI_LEN);
    expect(isValidEd2kUri(exactUri)).toBe(true);
    expect(parseEd2kUri(exactUri)!.name).toBe(exactName);

    // 4097 UTF-8 bytes (< 4096 UTF-16 code units) must be rejected
    const overByteUri = `${templatePrefix}${"白".repeat(cjkCount)}${"a".repeat(padBytes + 1)}${templateSuffix}`;
    expect(new TextEncoder().encode(overByteUri).length).toBe(MAX_ED2K_URI_LEN + 1);
    expect(overByteUri.length).toBeLessThan(MAX_ED2K_URI_LEN);
    expect(isValidEd2kUri(overByteUri)).toBe(false);
    expect(parseEd2kUri(overByteUri)).toBeNull();

    // 4-byte emoji "👑" (2 UTF-16 code units, 4 UTF-8 bytes) exceeding 4096 bytes while <= 4096 UTF-16 length
    const emojiOverUri = `${templatePrefix}${"👑".repeat(1050)}${templateSuffix}`;
    expect(emojiOverUri.length).toBeLessThan(MAX_ED2K_URI_LEN);
    expect(new TextEncoder().encode(emojiOverUri).length).toBeGreaterThan(MAX_ED2K_URI_LEN);
    expect(isValidEd2kUri(emojiOverUri)).toBe(false);
  });
});

describe("parseMixedLinks", () => {
  it("splits magnet, valid ed2k (with leading-zero dedupe), malformed ed2k, comments, blanks, and noise", () => {
    const ed2k1 = `ed2k://|file|100%_HD.mp4|00123|${MD4_A}|/`;
    const ed2k1Dup = `ed2k://|file|Renamed.mp4|123|${MD4_A.toLowerCase()}|h=XYZ|/`;
    const ed2k2 = `ed2k://|file|Second.mkv|456|${MD4_B}|/`;
    const ed2kOverflow = `ed2k://|file|TooBig.iso|9007199254740992|${MD4_A}|/`;
    const ed2kMalformed = "ed2k://|file|Broken|notanumber|badhash|/";
    const mag1 = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const mag2 = "MAGNET:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    const raw = [
      "",
      "   # comment line",
      `  ${mag1}  `,
      mag1,
      ed2k1,
      ed2k1Dup,
      ed2k2,
      ed2kOverflow,
      ed2kMalformed,
      mag2,
      "https://javdb.com/v/abc",
      "random noise text",
    ].join("\n");

    const res = parseMixedLinks(raw);
    expect(res.magnets).toEqual([mag1, mag2]);
    expect(res.ed2k).toEqual([ed2k1, ed2k2]);
    expect(res.invalidEd2k).toHaveLength(2);
    expect(res.invalidEd2k[0]).toContain("TooBig.iso");
    expect(res.invalidEd2k[1]).toContain("Broken");
    expect(res.ignored).toEqual(["https://javdb.com/v/abc", "random noise text"]);

    // Existing parseMagnetBatch remains unchanged and only returns magnets.
    expect(parseMagnetBatch(raw)).toEqual([mag1, mag2]);
  });
});
