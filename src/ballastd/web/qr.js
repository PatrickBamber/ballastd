import { svg } from "./dom.js";

const ECC_PER_BLOCK = [10, 16, 26, 18, 24, 16, 18, 22, 22, 26];
const BLOCKS = [1, 1, 1, 2, 2, 4, 4, 4, 5, 5];
const CODEWORDS = [26, 44, 70, 100, 134, 172, 196, 242, 292, 346];
const ALIGNMENT = [
  [],
  [6, 18],
  [6, 22],
  [6, 26],
  [6, 30],
  [6, 34],
  [6, 22, 38],
  [6, 24, 42],
  [6, 26, 46],
  [6, 28, 50],
];
const QUIET = 4;
const LEVEL_M = 0;
const PAD = [0xec, 0x11];
const MASKS = [
  (x, y) => (x + y) % 2 === 0,
  (x, y) => y % 2 === 0,
  (x) => x % 3 === 0,
  (x, y) => (x + y) % 3 === 0,
  (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0,
  (x, y) => ((x * y) % 2) + ((x * y) % 3) === 0,
  (x, y) => (((x * y) % 2) + ((x * y) % 3)) % 2 === 0,
  (x, y) => (((x + y) % 2) + ((x * y) % 3)) % 2 === 0,
];
const FINDER_LIKE = ["10111010000", "00001011101"];

const dataCodewords = (version) =>
  CODEWORDS[version - 1] - ECC_PER_BLOCK[version - 1] * BLOCKS[version - 1];

function multiply(a, b) {
  let product = 0;
  for (let bit = 7; bit >= 0; bit -= 1) {
    product = (product << 1) ^ ((product >>> 7) * 0x11d);
    product ^= ((b >>> bit) & 1) * a;
  }
  return product & 0xff;
}

function divisor(degree) {
  const result = new Array(degree).fill(0);
  result[degree - 1] = 1;
  let root = 1;
  for (let turn = 0; turn < degree; turn += 1) {
    for (let index = 0; index < degree; index += 1) {
      result[index] = multiply(result[index], root) ^ (result[index + 1] ?? 0);
    }
    root = multiply(root, 2);
  }
  return result;
}

function remainder(data, generator) {
  const result = generator.map(() => 0);
  for (const byte of data) {
    const factor = byte ^ result.shift();
    result.push(0);
    generator.forEach((coefficient, index) => (result[index] ^= multiply(coefficient, factor)));
  }
  return result;
}

function encode(bytes) {
  for (let version = 1; version <= CODEWORDS.length; version += 1) {
    const countBits = version < 10 ? 8 : 16;
    const room = dataCodewords(version) * 8;
    if (4 + countBits + bytes.length * 8 > room) continue;
    const bits = [];
    const put = (value, length) => {
      for (let bit = length - 1; bit >= 0; bit -= 1) bits.push((value >>> bit) & 1);
    };
    put(0b0100, 4);
    put(bytes.length, countBits);
    for (const byte of bytes) put(byte, 8);
    put(0, Math.min(4, room - bits.length));
    put(0, (8 - (bits.length % 8)) % 8);
    for (let turn = 0; bits.length < room; turn += 1) put(PAD[turn % 2], 8);
    const data = [];
    for (let at = 0; at < bits.length; at += 8) {
      data.push(bits.slice(at, at + 8).reduce((byte, bit) => (byte << 1) | bit, 0));
    }
    return { version, data };
  }
  throw new RangeError("The text is too long for a QR code.");
}

function interleave(version, data) {
  const count = BLOCKS[version - 1];
  const short = Math.floor(data.length / count);
  const shortBlocks = count - (data.length % count);
  const generator = divisor(ECC_PER_BLOCK[version - 1]);
  let at = 0;
  const blocks = Array.from({ length: count }, (_, index) => {
    const part = data.slice(at, (at += short + (index < shortBlocks ? 0 : 1)));
    return { part, check: remainder(part, generator) };
  });
  const columns = (name) => {
    const longest = Math.max(...blocks.map((block) => block[name].length));
    return Array.from({ length: longest }, (_, column) =>
      blocks.filter((block) => column < block[name].length).map((block) => block[name][column]),
    ).flat();
  };
  return [...columns("part"), ...columns("check")];
}

function bch(value, generator, degree) {
  let rest = value;
  for (let turn = 0; turn < degree; turn += 1) {
    rest = (rest << 1) ^ ((rest >>> (degree - 1)) * generator);
  }
  return (value << degree) | rest;
}

function blank(version) {
  const size = 17 + 4 * version;
  const grid = () => Array.from({ length: size }, () => new Array(size).fill(false));
  const dark = grid();
  const reserved = grid();
  const set = (x, y, on) => {
    dark[y][x] = Boolean(on);
    reserved[y][x] = true;
  };
  const square = (x, y, radius, light) => {
    for (let dy = -radius; dy <= radius; dy += 1) {
      for (let dx = -radius; dx <= radius; dx += 1) {
        const px = x + dx;
        const py = y + dy;
        if (px < 0 || py < 0 || px >= size || py >= size) continue;
        set(px, py, !light.includes(Math.max(Math.abs(dx), Math.abs(dy))));
      }
    }
  };
  for (let at = 0; at < size; at += 1) {
    set(6, at, at % 2 === 0);
    set(at, 6, at % 2 === 0);
  }
  square(3, 3, 4, [2, 4]);
  square(size - 4, 3, 4, [2, 4]);
  square(3, size - 4, 4, [2, 4]);
  const places = ALIGNMENT[version - 1];
  const last = places.at(-1);
  for (const x of places) {
    for (const y of places) {
      const onFinder = (x === 6 && y === 6) || (x === 6 && y === last) || (x === last && y === 6);
      if (!onFinder) square(x, y, 2, [1]);
    }
  }
  if (version >= 7) {
    const bits = bch(version, 0x1f25, 12);
    for (let index = 0; index < 18; index += 1) {
      const along = size - 11 + (index % 3);
      const across = Math.floor(index / 3);
      const on = (bits >>> index) & 1;
      set(along, across, on);
      set(across, along, on);
    }
  }
  return { size, dark, reserved, set };
}

function format({ size, set }, mask) {
  const bits = bch((LEVEL_M << 3) | mask, 0x537, 10) ^ 0x5412;
  const bit = (index) => (bits >>> index) & 1;
  for (let index = 0; index < 6; index += 1) set(8, index, bit(index));
  set(8, 7, bit(6));
  set(8, 8, bit(7));
  set(7, 8, bit(8));
  for (let index = 9; index < 15; index += 1) set(14 - index, 8, bit(index));
  for (let index = 0; index < 8; index += 1) set(size - 1 - index, 8, bit(index));
  for (let index = 8; index < 15; index += 1) set(8, size - 15 + index, bit(index));
  set(8, size - 8, true);
}

function fill({ size, dark, reserved }, codewords) {
  let at = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    const upward = ((right + 1) & 2) === 0;
    for (let step = 0; step < size; step += 1) {
      const y = upward ? size - 1 - step : step;
      for (const x of [right, right - 1]) {
        if (reserved[y][x] || at >= codewords.length * 8) continue;
        dark[y][x] = Boolean((codewords[at >>> 3] >>> (7 - (at & 7))) & 1);
        at += 1;
      }
    }
  }
}

function penalty(rows) {
  const size = rows.length;
  const lines = [
    ...rows.map((row) => row.map(Number).join("")),
    ...rows.map((_, x) => rows.map((row) => Number(row[x])).join("")),
  ];
  let score = 0;
  for (const line of lines) {
    for (const [run] of line.matchAll(/0{5,}|1{5,}/g)) score += run.length - 2;
    const framed = `0000${line}0000`;
    for (const pattern of FINDER_LIKE) {
      for (let at = framed.indexOf(pattern); at >= 0; at = framed.indexOf(pattern, at + 1)) {
        score += 40;
      }
    }
  }
  let count = 0;
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      const on = rows[y][x];
      count += Number(on);
      if (x && y && rows[y][x - 1] === on && rows[y - 1][x] === on && rows[y - 1][x - 1] === on) {
        score += 3;
      }
    }
  }
  const total = size * size;
  return score + 10 * Math.max(0, Math.ceil(Math.abs(count * 20 - total * 10) / total) - 1);
}

export function qrMatrix(text) {
  const { version, data } = encode([...new TextEncoder().encode(text)]);
  const picture = blank(version);
  format(picture, 0);
  fill(picture, interleave(version, data));
  let best = null;
  let lowest = Infinity;
  MASKS.forEach((mask, number) => {
    format(picture, number);
    const rows = picture.dark.map((row, y) =>
      row.map((on, x) => on !== (!picture.reserved[y][x] && mask(x, y))),
    );
    const score = penalty(rows);
    if (score < lowest) [best, lowest] = [rows, score];
  });
  return best;
}

export function qrPicture(text) {
  const rows = qrMatrix(text);
  const size = rows.length + 2 * QUIET;
  const path = rows
    .flatMap((row, y) =>
      row.map((on, x) => (on ? `M${x + QUIET} ${y + QUIET}h1v1h-1z` : "")),
    )
    .join("");
  return svg(
    "svg",
    {
      class: "qr",
      viewBox: `0 0 ${size} ${size}`,
      role: "img",
      "aria-label": "QR code for your phone",
    },
    svg("rect", { class: "qr-paper", width: size, height: size }),
    svg("path", { class: "qr-ink", d: path, "shape-rendering": "crispEdges" }),
  );
}
