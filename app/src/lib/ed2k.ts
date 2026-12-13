// Pure parser & validator for ed2k:// links and mixed magnet:/ed2k:// paste batches.
//
// Validation rules mirror Python sidecar's ed2k parser (linear string splitting,
// no super-linear backtracking regexes):
//   - Trimmed length <= MAX_ED2K_URI_LEN (4096), no CR/LF.
//   - Prefix case-insensitive `ed2k://|file|`, split by `|` >= 6 segments, ending with `/`.
//   - Non-empty filename (safe decodeURIComponent fallback on malformed `%`).
//   - Pure ASCII digit filesize in [1, MAX_ED2K_FILE_SIZE (2^53 - 1)].
//   - 32-char hex MD4.
//   - Canonical dedupe key: `ed2k:<md4.lower>:<int(filesize)>` (strips leading zeros).

export const MAX_ED2K_URI_LEN = 4096;
export const MAX_ED2K_FILE_SIZE = 9007199254740991; // Number.MAX_SAFE_INTEGER (2^53 - 1)
const MAX_INVALID_SNIPPET_LEN = 64;
const MAX_ED2K_FILE_SIZE_BIGINT = BigInt(MAX_ED2K_FILE_SIZE);
const utf8Encoder = new TextEncoder();

export interface ParsedEd2k {
  name: string;
  sizeBytes: number;
  md4: string;
  key: string;
}

export interface MixedLinksResult {
  magnets: string[];
  ed2k: string[];
  invalidEd2k: string[];
  ignored: string[];
}

function safeDecodeFilename(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export function parseEd2kUri(raw: string): ParsedEd2k | null {
  if (typeof raw !== "string") return null;
  if (raw.includes("\r") || raw.includes("\n")) return null;
  const trimmed = raw.trim();
  if (trimmed.length === 0) return null;
  if (utf8Encoder.encode(trimmed).length > MAX_ED2K_URI_LEN) return null;
  if (!trimmed.endsWith("/")) return null;

  const parts = trimmed.split("|");
  if (parts.length < 6) return null;
  if (parts[0].toLowerCase() !== "ed2k://") return null;
  if (parts[1].toLowerCase() !== "file") return null;

  const rawName = parts[2];
  const sizeStr = parts[3];
  const md4Raw = parts[4];

  if (!rawName) return null;
  if (!/^[0-9]+$/.test(sizeStr)) return null;
  if (!/^[0-9a-fA-F]{32}$/.test(md4Raw)) return null;

  let sizeBig: bigint;
  try {
    sizeBig = BigInt(sizeStr);
  } catch {
    return null;
  }
  if (sizeBig < 1n || sizeBig > MAX_ED2K_FILE_SIZE_BIGINT) return null;

  const sizeBytes = Number(sizeBig);
  const md4 = md4Raw.toLowerCase();
  return {
    name: safeDecodeFilename(rawName),
    sizeBytes,
    md4,
    key: `ed2k:${md4}:${sizeBytes}`,
  };
}

export function isValidEd2kUri(raw: string): boolean {
  return parseEd2kUri(raw) !== null;
}

export function parseEd2kKey(raw: string): string | null {
  const parsed = parseEd2kUri(raw);
  return parsed ? parsed.key : null;
}

/**
 * Split a pasted text block containing magnet:, ed2k://, comments (#), blank lines,
 * and arbitrary text into separate deduped lists.
 */
export function parseMixedLinks(raw: string): MixedLinksResult {
  const magnets: string[] = [];
  const ed2k: string[] = [];
  const invalidEd2k: string[] = [];
  const ignored: string[] = [];

  const seenMagnets = new Set<string>();
  const seenEd2kKeys = new Set<string>();

  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (/^magnet:/i.test(trimmed)) {
      if (!seenMagnets.has(trimmed)) {
        seenMagnets.add(trimmed);
        magnets.push(trimmed);
      }
      continue;
    }

    if (/^ed2k:\/\//i.test(trimmed)) {
      const parsed = parseEd2kUri(trimmed);
      if (parsed) {
        if (!seenEd2kKeys.has(parsed.key)) {
          seenEd2kKeys.add(parsed.key);
          ed2k.push(trimmed);
        }
      } else {
        invalidEd2k.push(
          trimmed.length > MAX_INVALID_SNIPPET_LEN
            ? trimmed.slice(0, MAX_INVALID_SNIPPET_LEN)
            : trimmed,
        );
      }
      continue;
    }

    ignored.push(trimmed);
  }

  return { magnets, ed2k, invalidEd2k, ignored };
}
