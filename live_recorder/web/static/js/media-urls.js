// The addresses of the program's pictures and streams, in one place.
import { enc } from "./dom.js";
import { TOKEN, now } from "./store.js";

const stillUrl = (r) => `/api/snap/${enc(r.key)}/still?v=${Math.floor(r.snap.still)}`;
export const frameUrl = (r, i) => `/api/snap/${enc(r.key)}/frame/${i}?v=${r.snap.frames_ts}`;
export const clipUrl = (r) => `/api/snap/${enc(r.key)}/clip/${r.snap.clip}`;

/** The room's own still, else the page's picture (changes every `bucketSeconds`), else "". */
export function stillOrCoverUrl(r, bucketSeconds) {
  if (r.snap.still) return stillUrl(r);
  return r.cover ? `/api/thumb/${enc(r.key)}?b=${Math.floor(now() / bucketSeconds)}` : "";
}

/** The live view of a room. A fresh address every time: the browser must not reuse an earlier, finished stream. */
export const previewUrl = (key, mode, origin = "") => `${origin}/api/preview/${enc(key)}?t=${enc(TOKEN)}&mode=${mode}&n=${Date.now()}`;
