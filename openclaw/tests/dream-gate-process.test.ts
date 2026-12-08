import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import * as path from "node:path";

import { afterEach, describe, expect, it } from "vitest";

import {
  DreamStateLockedError,
  getDreamState,
  incrementSessionCount,
} from "../dream-gate.ts";


describe("Dream Gate cross-process state lock", () => {
  const stateDirs: string[] = [];

  afterEach(() => {
    for (const stateDir of stateDirs.splice(0)) {
      rmSync(stateDir, { recursive: true, force: true });
    }
  });

  it("fails fast while another process owns the state lock and succeeds after release", async () => {
    const stateDir = mkdtempSync(path.join(tmpdir(), "dream-state-process-"));
    stateDirs.push(stateDir);
    const lockPath = path.join(stateDir, "dream-state.lock");
    const childScript = `
      const fs = require("node:fs");
      const lockPath = process.argv[1];
      fs.writeFileSync(lockPath, JSON.stringify({ pid: process.pid }), { flag: "wx" });
      process.stdout.write("locked\\n");
      process.stdin.once("data", () => {
        fs.unlinkSync(lockPath);
        process.exit(0);
      });
      process.stdin.resume();
    `;
    const lockOwner = spawn(process.execPath, ["-e", childScript, lockPath], {
      stdio: ["pipe", "pipe", "pipe"],
    });

    try {
      const [output] = await once(lockOwner.stdout!, "data");
      expect(String(output)).toContain("locked");
      expect(() => incrementSessionCount(stateDir, "session-parent")).toThrow(
        DreamStateLockedError,
      );
      expect(getDreamState(stateDir)).toEqual({
        lastConsolidatedAt: 0,
        sessionsSince: 0,
        lastSessionId: null,
      });
    } finally {
      lockOwner.stdin!.end("release\n");
      const [exitCode] = await once(lockOwner, "exit");
      expect(exitCode).toBe(0);
    }

    incrementSessionCount(stateDir, "session-parent");

    expect(getDreamState(stateDir)).toEqual({
      lastConsolidatedAt: 0,
      sessionsSince: 1,
      lastSessionId: "session-parent",
    });
  });
});
