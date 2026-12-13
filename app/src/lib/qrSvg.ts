// Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, EC Level M, v1–v10)
// producing CSP-safe inline <svg> with no external or data: URIs.

export interface QrMatrix {
  version: number;
  size: number;
  modules: boolean[][];
}

export interface QrSvgData {
  version: number;
  size: number;
  viewBoxSize: number;
  viewBox: string;
  pathD: string;
  svg: string;
}

interface VersionSpec {
  version: number;
  byteCapacity: number;
  totalDataCodewords: number;
  ecCodewordsPerBlock: number;
  blocks: readonly [count: number, dataCodewords: number][];
  alignmentCenters: readonly number[];
}

// ISO/IEC 18004 Table 9 (Error Correction Level M) + Annex E alignment centers
const VERSION_SPECS: readonly VersionSpec[] = [
  { version: 1, byteCapacity: 14, totalDataCodewords: 16, ecCodewordsPerBlock: 10, blocks: [[1, 16]], alignmentCenters: [] },
  { version: 2, byteCapacity: 26, totalDataCodewords: 28, ecCodewordsPerBlock: 16, blocks: [[1, 28]], alignmentCenters: [6, 18] },
  { version: 3, byteCapacity: 42, totalDataCodewords: 44, ecCodewordsPerBlock: 26, blocks: [[1, 44]], alignmentCenters: [6, 22] },
  { version: 4, byteCapacity: 62, totalDataCodewords: 64, ecCodewordsPerBlock: 18, blocks: [[2, 32]], alignmentCenters: [6, 26] },
  { version: 5, byteCapacity: 84, totalDataCodewords: 86, ecCodewordsPerBlock: 24, blocks: [[2, 43]], alignmentCenters: [6, 30] },
  { version: 6, byteCapacity: 106, totalDataCodewords: 108, ecCodewordsPerBlock: 16, blocks: [[4, 27]], alignmentCenters: [6, 34] },
  { version: 7, byteCapacity: 122, totalDataCodewords: 124, ecCodewordsPerBlock: 18, blocks: [[4, 31]], alignmentCenters: [6, 22, 38] },
  { version: 8, byteCapacity: 152, totalDataCodewords: 154, ecCodewordsPerBlock: 22, blocks: [[2, 38], [2, 39]], alignmentCenters: [6, 24, 42] },
  { version: 9, byteCapacity: 180, totalDataCodewords: 182, ecCodewordsPerBlock: 22, blocks: [[3, 36], [2, 37]], alignmentCenters: [6, 26, 46] },
  { version: 10, byteCapacity: 213, totalDataCodewords: 216, ecCodewordsPerBlock: 26, blocks: [[4, 43], [1, 44]], alignmentCenters: [6, 28, 50] },
];

// GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) {
    GF_EXP[i] = GF_EXP[i - 255];
  }
})();

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(degree: number): Uint8Array {
  let poly = new Uint8Array([1]);
  for (let i = 0; i < degree; i++) {
    const next = new Uint8Array(poly.length + 1);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function rsRemainder(data: Uint8Array, ecCount: number): Uint8Array {
  const gen = rsGeneratorPoly(ecCount);
  const rem = new Uint8Array(ecCount);
  for (let i = 0; i < data.length; i++) {
    const factor = data[i] ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

function encodeDataCodewords(bytes: Uint8Array, spec: VersionSpec): Uint8Array {
  const totalBits = spec.totalDataCodewords * 8;
  const bits: number[] = [];
  const pushBits = (val: number, len: number) => {
    for (let i = len - 1; i >= 0; i--) {
      bits.push((val >>> i) & 1);
    }
  };

  // Mode indicator: Byte mode = 0100
  pushBits(0b0100, 4);
  // Character count indicator: 8 bits for v1–v9, 16 bits for v10+
  const countBits = spec.version <= 9 ? 8 : 16;
  pushBits(bytes.length, countBits);
  for (const b of bytes) {
    pushBits(b, 8);
  }

  // Terminator (up to 4 zero bits)
  const termLen = Math.min(4, totalBits - bits.length);
  for (let i = 0; i < termLen; i++) bits.push(0);

  // Pad to byte boundary
  while (bits.length % 8 !== 0) bits.push(0);

  const out = new Uint8Array(spec.totalDataCodewords);
  let byteIdx = 0;
  for (let i = 0; i < bits.length; i += 8) {
    let val = 0;
    for (let b = 0; b < 8; b++) val = (val << 1) | bits[i + b];
    out[byteIdx++] = val;
  }

  // Pad codewords alternating 0xEC, 0x11
  let padToggle = true;
  while (byteIdx < spec.totalDataCodewords) {
    out[byteIdx++] = padToggle ? 0xec : 0x11;
    padToggle = !padToggle;
  }
  return out;
}

function buildFinalBitStream(dataCodewords: Uint8Array, spec: VersionSpec): number[] {
  const dataBlocks: Uint8Array[] = [];
  const ecBlocks: Uint8Array[] = [];
  let offset = 0;
  for (const [count, dc] of spec.blocks) {
    for (let i = 0; i < count; i++) {
      const block = dataCodewords.subarray(offset, offset + dc);
      offset += dc;
      dataBlocks.push(block);
      ecBlocks.push(rsRemainder(block, spec.ecCodewordsPerBlock));
    }
  }

  const maxDataLen = Math.max(...dataBlocks.map((b) => b.length));
  const interleaved: number[] = [];
  for (let i = 0; i < maxDataLen; i++) {
    for (const block of dataBlocks) {
      if (i < block.length) interleaved.push(block[i]);
    }
  }
  for (let i = 0; i < spec.ecCodewordsPerBlock; i++) {
    for (const block of ecBlocks) {
      interleaved.push(block[i]);
    }
  }

  const bits: number[] = [];
  for (const cw of interleaved) {
    for (let i = 7; i >= 0; i--) {
      bits.push((cw >>> i) & 1);
    }
  }
  return bits;
}

function computeFormatBits(mask: number): number {
  // EC Level M = 00
  const data = (0b00 << 3) | (mask & 0b111);
  let rem = data << 10;
  for (let i = 14; i >= 10; i--) {
    if ((rem >>> i) & 1) rem ^= 0x537 << (i - 10);
  }
  return ((data << 10) | rem) ^ 0x5412;
}

function computeVersionBits(version: number): number {
  let rem = version << 12;
  for (let i = 17; i >= 12; i--) {
    if ((rem >>> i) & 1) rem ^= 0x1f25 << (i - 12);
  }
  return (version << 12) | rem;
}

function createBaseMatrix(spec: VersionSpec): { modules: boolean[][]; isFunction: boolean[][] } {
  const size = 17 + 4 * spec.version;
  const modules: boolean[][] = Array.from({ length: size }, () => Array<boolean>(size).fill(false));
  const isFunction: boolean[][] = Array.from({ length: size }, () => Array<boolean>(size).fill(false));

  const setFunc = (r: number, c: number, dark: boolean) => {
    if (r < 0 || r >= size || c < 0 || c >= size) return;
    modules[r][c] = dark;
    isFunction[r][c] = true;
  };

  // Finder patterns + separators
  const drawFinder = (top: number, left: number) => {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = top + dr;
        const c = left + dc;
        if (r < 0 || r >= size || c < 0 || c >= size) continue;
        const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
        const dark =
          inOuter &&
          (dr === 0 ||
            dr === 6 ||
            dc === 0 ||
            dc === 6 ||
            (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4));
        setFunc(r, c, dark);
      }
    }
  };
  drawFinder(0, 0);
  drawFinder(0, size - 7);
  drawFinder(size - 7, 0);

  // Timing patterns
  for (let i = 8; i < size - 8; i++) {
    setFunc(6, i, i % 2 === 0);
    setFunc(i, 6, i % 2 === 0);
  }

  // Alignment patterns
  const centers = spec.alignmentCenters;
  for (let i = 0; i < centers.length; i++) {
    for (let j = 0; j < centers.length; j++) {
      const cr = centers[i];
      const cc = centers[j];
      // Skip corners overlapping the 3 finder patterns
      const isTopLeft = i === 0 && j === 0;
      const isTopRight = i === 0 && j === centers.length - 1;
      const isBottomLeft = i === centers.length - 1 && j === 0;
      if (isTopLeft || isTopRight || isBottomLeft) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc));
          setFunc(cr + dr, cc + dc, dist !== 1);
        }
      }
    }
  }

  // Reserve format information areas
  for (let i = 0; i <= 8; i++) {
    if (i !== 6) {
      setFunc(8, i, false);
      setFunc(i, 8, false);
    }
  }
  for (let i = 0; i < 8; i++) {
    setFunc(8, size - 1 - i, false);
  }
  for (let i = 0; i < 7; i++) {
    setFunc(size - 1 - i, 8, false);
  }

  // Fixed dark module
  setFunc(4 * spec.version + 9, 8, true);

  // Version information (v7–v10)
  if (spec.version >= 7) {
    const vBits = computeVersionBits(spec.version);
    for (let i = 0; i < 18; i++) {
      const dark = ((vBits >>> i) & 1) === 1;
      const a = Math.floor(i / 3);
      const b = size - 11 + (i % 3);
      setFunc(a, b, dark);
      setFunc(b, a, dark);
    }
  }

  return { modules, isFunction };
}

function writeFormatInfo(modules: boolean[][], mask: number): void {
  const size = modules.length;
  const bits = computeFormatBits(mask);

  // Top-left around finder
  for (let i = 0; i <= 5; i++) modules[8][i] = ((bits >>> (14 - i)) & 1) === 1;
  modules[8][7] = ((bits >>> 8) & 1) === 1;
  modules[8][8] = ((bits >>> 7) & 1) === 1;
  modules[7][8] = ((bits >>> 6) & 1) === 1;
  for (let i = 9; i < 15; i++) modules[14 - i][8] = ((bits >>> (14 - i)) & 1) === 1;

  // Bottom-left & top-right
  for (let i = 0; i < 8; i++) modules[8][size - 1 - i] = ((bits >>> i) & 1) === 1;
  for (let i = 0; i < 7; i++) modules[size - 1 - i][8] = ((bits >>> (14 - i)) & 1) === 1;
}

function placeDataBits(modules: boolean[][], isFunction: boolean[][], bits: number[]): void {
  const size = modules.length;
  let bitIdx = 0;
  let upward = true;

  for (let rightCol = size - 1; rightCol >= 1; rightCol -= 2) {
    if (rightCol === 6) rightCol = 5;
    for (let step = 0; step < size; step++) {
      const r = upward ? size - 1 - step : step;
      for (let dc = 0; dc < 2; dc++) {
        const c = rightCol - dc;
        if (!isFunction[r][c]) {
          const dark = bitIdx < bits.length ? bits[bitIdx] === 1 : false;
          modules[r][c] = dark;
          bitIdx++;
        }
      }
    }
    upward = !upward;
  }
}

function maskBit(mask: number, r: number, c: number): boolean {
  switch (mask) {
    case 0: return (r + c) % 2 === 0;
    case 1: return r % 2 === 0;
    case 2: return c % 3 === 0;
    case 3: return (r + c) % 3 === 0;
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
    case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
    default: return false;
  }
}

function evaluatePenalty(modules: boolean[][]): number {
  const size = modules.length;
  let penalty = 0;

  // N1: 5+ consecutive same-color modules in row/col
  const evalLine = (get: (i: number) => boolean) => {
    let runColor = get(0);
    let runLen = 1;
    for (let i = 1; i < size; i++) {
      const cur = get(i);
      if (cur === runColor) {
        runLen++;
      } else {
        if (runLen >= 5) penalty += 3 + (runLen - 5);
        runColor = cur;
        runLen = 1;
      }
    }
    if (runLen >= 5) penalty += 3 + (runLen - 5);
  };
  for (let r = 0; r < size; r++) evalLine((c) => modules[r][c]);
  for (let c = 0; c < size; c++) evalLine((r) => modules[r][c]);

  // N2: 2x2 same-color blocks
  for (let r = 0; r < size - 1; r++) {
    for (let c = 0; c < size - 1; c++) {
      const v = modules[r][c];
      if (v === modules[r][c + 1] && v === modules[r + 1][c] && v === modules[r + 1][c + 1]) {
        penalty += 3;
      }
    }
  }

  // N3: finder-like 1:1:3:1:1 with 4 light modules on either side
  const matchFinder = (arr: boolean[], i: number): boolean =>
    arr[i] && !arr[i + 1] && arr[i + 2] && arr[i + 3] && arr[i + 4] && !arr[i + 5] && arr[i + 6];
  const isFourLight = (arr: boolean[], i: number): boolean =>
    !arr[i] && !arr[i + 1] && !arr[i + 2] && !arr[i + 3];
  const evalFinderLine = (arr: boolean[]) => {
    for (let i = 0; i <= size - 11; i++) {
      if (matchFinder(arr, i) && isFourLight(arr, i + 7)) penalty += 40;
      if (isFourLight(arr, i) && matchFinder(arr, i + 4)) penalty += 40;
    }
  };
  for (let r = 0; r < size; r++) evalFinderLine(modules[r]);
  for (let c = 0; c < size; c++) {
    const col = Array.from({ length: size }, (_, r) => modules[r][c]);
    evalFinderLine(col);
  }

  // N4: dark/light balance
  let darkCount = 0;
  for (let r = 0; r < size; r++) {
    for (let c = 0; c < size; c++) {
      if (modules[r][c]) darkCount++;
    }
  }
  const percent = (darkCount * 100) / (size * size);
  const k = Math.floor(Math.abs(percent - 50) / 5);
  penalty += k * 10;

  return penalty;
}

export function encodeQrMatrix(text: string): QrMatrix {
  if (typeof text !== "string" || text.length === 0) {
    throw new Error("QR payload must be a non-empty string");
  }
  const bytes = new TextEncoder().encode(text);
  const spec = VERSION_SPECS.find((s) => bytes.length <= s.byteCapacity);
  if (!spec) {
    throw new Error(`QR payload too long (${bytes.length} bytes; max 213 bytes)`);
  }

  const dataCw = encodeDataCodewords(bytes, spec);
  const bits = buildFinalBitStream(dataCw, spec);
  const { modules: base, isFunction } = createBaseMatrix(spec);
  placeDataBits(base, isFunction, bits);

  const size = base.length;
  let bestModules: boolean[][] | null = null;
  let bestPenalty = Number.POSITIVE_INFINITY;

  for (let mask = 0; mask < 8; mask++) {
    const candidate = base.map((row, r) =>
      row.map((val, c) => (isFunction[r][c] ? val : val !== maskBit(mask, r, c))),
    );
    writeFormatInfo(candidate, mask);
    const penalty = evaluatePenalty(candidate);
    if (penalty < bestPenalty) {
      bestPenalty = penalty;
      bestModules = candidate;
    }
  }

  return {
    version: spec.version,
    size,
    modules: bestModules!,
  };
}

export function encodeQrSvgData(text: string, quietZone = 4): QrSvgData {
  const { version, size, modules } = encodeQrMatrix(text);
  const qz = Math.max(0, Math.floor(quietZone));
  const viewBoxSize = size + qz * 2;
  const cmds: string[] = [];

  for (let r = 0; r < size; r++) {
    let c = 0;
    while (c < size) {
      if (!modules[r][c]) {
        c++;
        continue;
      }
      const start = c;
      while (c < size && modules[r][c]) c++;
      const run = c - start;
      cmds.push(`M${start + qz},${r + qz}h${run}v1h-${run}z`);
    }
  }

  const pathD = cmds.join("");
  const viewBox = `0 0 ${viewBoxSize} ${viewBoxSize}`;
  // Deliberately omit xmlns="http://www.w3.org/2000/svg" so the inline HTML5 SVG
  // carries zero http://, https://, or data: substrings.
  const svg =
    `<svg viewBox="${viewBox}" role="img" aria-label="115 QR Code" shape-rendering="crispEdges">` +
    `<rect width="${viewBoxSize}" height="${viewBoxSize}" fill="#ffffff"/>` +
    `<path d="${pathD}" fill="#000000"/>` +
    `</svg>`;

  return { version, size, viewBoxSize, viewBox, pathD, svg };
}

export function renderQrSvg(text: string, quietZone = 4): string {
  return encodeQrSvgData(text, quietZone).svg;
}
