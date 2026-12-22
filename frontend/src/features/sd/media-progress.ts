/** Where a visitor stopped. Kept in their own browser, never on the server. */
const KEY = "sd.media.progress";
const RATE_KEY = "sd.media.rate";
const READER_KEY = "sd.reader";
const MAX_ENTRIES = 200;

export const PLAYBACK_RATES = [0.75, 1, 1.25, 1.5, 1.75, 2] as const;
export const READER_THEMES = ["light", "sepia", "dark"] as const;
export type ReaderTheme = (typeof READER_THEMES)[number];
export const MIN_TEXT_SIZE = 80;
export const MAX_TEXT_SIZE = 200;

export interface MediaProgress {
  /** When it was saved, to forget the oldest first */
  at: number;
  /** Seconds into an audiobook */
  time?: number;
  /** Place in an EPUB, as epub.js writes it */
  place?: string;
}

export interface ReaderSettings {
  size: number;
  theme: ReaderTheme;
}

type Store = Pick<Storage, "getItem" | "setItem">;

function read(store: Store, key: string): unknown {
  // Storage can be blocked, full or edited by hand
  try {
    return JSON.parse(store.getItem(key) ?? "null");
  } catch {
    return null;
  }
}

function write(store: Store, key: string, value: unknown) {
  try {
    store.setItem(key, JSON.stringify(value));
  } catch {
    // Reading and listening work without it
  }
}

function entries(store: Store): Record<string, MediaProgress> {
  const saved = read(store, KEY);
  return saved && typeof saved === "object" && !Array.isArray(saved)
    ? (saved as Record<string, MediaProgress>)
    : {};
}

export function loadProgress(
  id: string,
  store: Store = localStorage,
): MediaProgress | null {
  return new Map(Object.entries(entries(store))).get(id) ?? null;
}

export function saveProgress(
  id: string,
  progress: Omit<MediaProgress, "at">,
  store: Store = localStorage,
  now = Date.now(),
) {
  const all = Object.entries(entries(store)).filter(([key]) => key !== id);
  all.push([id, { ...progress, at: now }]);
  all.sort(([, a], [, b]) => b.at - a.at);
  write(store, KEY, Object.fromEntries(all.slice(0, MAX_ENTRIES)));
}

/** Where to go on listening. 0 at the start, near the end or in a new file. */
export function resumeTime(saved: MediaProgress | null, duration: number) {
  const time = saved?.time;
  return typeof time === "number" &&
    Number.isFinite(time) &&
    time >= 10 &&
    time < duration - 15
    ? time
    : 0;
}

export function formatClock(seconds: number) {
  const total = Math.max(0, Math.floor(seconds));
  const pad = (value: number) => String(value).padStart(2, "0");
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  return hours
    ? `${hours}:${pad(minutes)}:${pad(total % 60)}`
    : `${minutes}:${pad(total % 60)}`;
}

export function loadRate(store: Store = localStorage): number {
  const rate = read(store, RATE_KEY);
  return PLAYBACK_RATES.find((option) => option === rate) ?? 1;
}

export function saveRate(rate: number, store: Store = localStorage) {
  write(store, RATE_KEY, rate);
}

export function clampTextSize(size: number) {
  return Math.min(MAX_TEXT_SIZE, Math.max(MIN_TEXT_SIZE, Math.round(size)));
}

export function loadReaderSettings(
  store: Store = localStorage,
): ReaderSettings {
  const saved = read(store, READER_KEY) as Partial<ReaderSettings> | null;
  return {
    size: Number.isFinite(saved?.size) ? clampTextSize(saved!.size!) : 100,
    theme: READER_THEMES.find((theme) => theme === saved?.theme) ?? "light",
  };
}

export function saveReaderSettings(
  settings: ReaderSettings,
  store: Store = localStorage,
) {
  write(store, READER_KEY, settings);
}
