/**
 * Dream Gate — activity tracking, gate logic, and lock mechanism
 * for automatic memory consolidation.
 *
 * State persists in the plugin's stateDir so it survives gateway restarts.
 * Lock prevents concurrent consolidation runs.
 */

import * as path from "node:path";
import { readText, writeText, mkdirp, rename, unlink } from "./fs-safe.ts";

// ============================================================================
// Types
// ============================================================================

interface DreamState {
  lastConsolidatedAt: number; // ms since epoch, 0 = never
  sessionsSince: number; // interactive sessions since last consolidation
  lastSessionId: string | null;
}

interface DreamLock {
  pid: number;
  startedAt: number;
}

interface DreamGateConfig {
  minHours: number;
  minSessions: number;
  minMemories: number;
}

const DEFAULTS: DreamGateConfig = {
  minHours: 24,
  minSessions: 5,
  minMemories: 20,
};

const LOCK_STALE_MS = 60 * 60 * 1000; // 1 hour
let stateWriteSequence = 0;

export class DreamStateLockedError extends Error {
  constructor() {
    super("Dream state is being updated by another process");
    this.name = "DreamStateLockedError";
  }
}

// ============================================================================
// State Persistence
// ============================================================================

function statePath(stateDir: string): string {
  return path.join(stateDir, "dream-state.json");
}

function lockPath(stateDir: string): string {
  return path.join(stateDir, "dream.lock");
}

function stateMutationLockPath(stateDir: string): string {
  return path.join(stateDir, "dream-state.lock");
}

function ensureDir(dir: string): void {
  try {
    mkdirp(dir);
  } catch {
    /* exists */
  }
}

function readState(stateDir: string): DreamState {
  try {
    const raw = readText(statePath(stateDir));
    return JSON.parse(raw) as DreamState;
  } catch {
    return { lastConsolidatedAt: 0, sessionsSince: 0, lastSessionId: null };
  }
}

function writeState(stateDir: string, state: DreamState): void {
  ensureDir(stateDir);
  const targetPath = statePath(stateDir);
  const tempPath = `${targetPath}.${process.pid}.${++stateWriteSequence}.tmp`;
  try {
    writeText(tempPath, JSON.stringify(state, null, 2));
    rename(tempPath, targetPath);
  } catch (error) {
    try {
      unlink(tempPath);
    } catch {
      /* temp file was never created or is already gone */
    }
    throw error;
  }
}

function mutateState(
  stateDir: string,
  mutation: (state: DreamState) => DreamState | null,
): void {
  ensureDir(stateDir);
  const mutationLockPath = stateMutationLockPath(stateDir);
  try {
    writeText(
      mutationLockPath,
      JSON.stringify({ pid: process.pid, startedAt: Date.now() }),
      { flag: "wx" },
    );
  } catch (error) {
    if ((error as NodeJS.ErrnoException)?.code === "EEXIST") {
      throw new DreamStateLockedError();
    }
    throw error;
  }

  try {
    const nextState = mutation(readState(stateDir));
    if (nextState !== null) {
      writeState(stateDir, nextState);
    }
  } finally {
    try {
      unlink(mutationLockPath);
    } catch {
      /* lock was externally removed; mutation has already succeeded or failed */
    }
  }
}

// ============================================================================
// Session Tracking
// ============================================================================

/**
 * Called from agent_end on every interactive turn.
 * Increments session counter (deduped by sessionId).
 */
export function incrementSessionCount(
  stateDir: string,
  sessionId: string,
): void {
  mutateState(stateDir, (state) =>
    state.lastSessionId === sessionId
      ? null
      : {
          ...state,
          sessionsSince: state.sessionsSince + 1,
          lastSessionId: sessionId,
        },
  );
}

// ============================================================================
// Gate Logic
// ============================================================================

/**
 * Check cheap gates (time + sessions). These are local file reads only.
 * Call this BEFORE any API calls. If this fails, skip the expensive
 * memory count check entirely.
 */
export function checkCheapGates(
  stateDir: string,
  config: { minHours?: number; minSessions?: number },
): { proceed: boolean; reason?: string } {
  const minHours = config.minHours ?? DEFAULTS.minHours;
  const minSessions = config.minSessions ?? DEFAULTS.minSessions;
  const state = readState(stateDir);

  // Gate 1: Time (one local file read)
  const hoursSince = (Date.now() - state.lastConsolidatedAt) / 3_600_000;
  if (hoursSince < minHours) {
    return {
      proceed: false,
      reason: `time: ${hoursSince.toFixed(1)}h < ${minHours}h`,
    };
  }

  // Gate 2: Sessions (same file, already read)
  if (state.sessionsSince < minSessions) {
    return {
      proceed: false,
      reason: `sessions: ${state.sessionsSince} < ${minSessions}`,
    };
  }

  return { proceed: true };
}

/**
 * Check expensive memory count gate. Only call AFTER checkCheapGates passes.
 */
export function checkMemoryGate(
  memoryCount: number,
  config: { minMemories?: number },
): { pass: boolean; reason?: string } {
  const minMemories = config.minMemories ?? DEFAULTS.minMemories;
  if (memoryCount < minMemories) {
    return { pass: false, reason: `memories: ${memoryCount} < ${minMemories}` };
  }
  return { pass: true };
}

// ============================================================================
// Lock
// ============================================================================

/**
 * Try to acquire the dream lock. Returns true if acquired.
 * Stale locks (older than 1 hour) are reclaimed.
 */
export function acquireDreamLock(stateDir: string): boolean {
  ensureDir(stateDir);
  const lp = lockPath(stateDir);

  // Check existing lock
  try {
    const raw = readText(lp);
    const lock = JSON.parse(raw) as DreamLock;
    const age = Date.now() - lock.startedAt;
    if (age < LOCK_STALE_MS) {
      return false; // Held and not stale
    }
    // Stale lock — remove it before attempting exclusive create
    try {
      unlink(lp);
    } catch {
      /* race ok */
    }
  } catch {
    // No lock file, proceed
  }

  // Atomic create with exclusive flag (wx). If two processes race,
  // only one succeeds. The other gets EEXIST.
  const lock: DreamLock = { pid: process.pid, startedAt: Date.now() };
  try {
    writeText(lp, JSON.stringify(lock), { flag: "wx" });
    return true;
  } catch {
    return false; // Lost race
  }
}

/**
 * Release the dream lock and record successful completion.
 */
export function releaseDreamLock(stateDir: string): void {
  try {
    unlink(lockPath(stateDir));
  } catch {
    /* already gone */
  }
}

/**
 * Record that consolidation completed. Resets session counter.
 */
export function recordDreamCompletion(stateDir: string): void {
  mutateState(stateDir, (state) => ({
    ...state,
    lastConsolidatedAt: Date.now(),
    sessionsSince: 0,
    lastSessionId: null,
  }));
}

/**
 * Get current dream state for logging/diagnostics.
 */
export function getDreamState(stateDir: string): DreamState {
  return readState(stateDir);
}
