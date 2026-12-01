/**
 * discord-agent gate: defense in depth inside every Pi worker.
 *
 * The primary boundaries are outside Pi: tiers without file tools get no file or shell
 * tools, the tools service checks a signed tier token, and the exec mode with its code
 * ceiling (discord_agent.execmode) decides whether bash exists at all. This extension
 * knows no tier names; the daemon tells it what is allowed:
 *  - a tool allowlist from DAGENT_ALLOWED_TOOLS (patterns with `*`) and a denylist
 *    from DAGENT_DENIED_TOOLS, so a tool that slipped into the active set by any
 *    route is still refused;
 *  - file tools (read/grep/find/ls): only with DAGENT_FILE_TOOLS=1, inside
 *    DAGENT_READ_ROOTS and never under a credential path (DAGENT_DENY_PATHS), after
 *    resolving symlinks;
 *  - bash (exec modes bash and bash-sandbox, DAGENT_BASH_ALLOWED=1): runs in
 *    DAGENT_BASH_CWD (a bound workspace, else the scratch directory) with a
 *    scrubbed environment; commands that reach other machines, control services or
 *    publish need the operator's OK in the terminal UI and are refused anywhere else;
 *    credential reads are refused outright (rules in ./lib/rules.ts);
 *  - bash-sandbox: every command is wrapped by @anthropic-ai/sandbox-runtime
 *    (Seatbelt on macOS, bubblewrap on Linux) with the policy in ./lib/sandbox.ts.
 *    If no sandbox can start, bash refuses to run instead of running unsandboxed;
 *  - `/agent-tools`, which reports the active tool set (used by security tests).
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createBashToolDefinition } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { checkBash, checkPathTool, realish, type RuleContext, scrubEnv } from "./lib/rules.ts";
import { sandboxConfig, sandboxEnv } from "./lib/sandbox.ts";

const tier = process.env.DAGENT_TIER ?? "";
const fileTools = process.env.DAGENT_FILE_TOOLS === "1";
const bashAllowed = process.env.DAGENT_BASH_ALLOWED === "1";
const execMode = process.env.DAGENT_EXEC ?? "none";
const list = (value: string | undefined, sep: string) =>
  (value ?? "").split(sep).map((s) => s.trim()).filter(Boolean);
const allowed = list(process.env.DAGENT_ALLOWED_TOOLS, ",");
const denied = new Set(list(process.env.DAGENT_DENIED_TOOLS, ","));
const readRoots = list(process.env.DAGENT_READ_ROOTS, path.delimiter).map(realish);
const scratch = process.env.DAGENT_SCRATCH || process.cwd();
const bashCwd = process.env.DAGENT_BASH_CWD || scratch;
// Where bash may write: the scratch directory, plus a bound workspace marked writable.
const writable = [scratch, ...list(process.env.DAGENT_WRITABLE_ROOTS, path.delimiter)];
const PATH_TOOLS = new Set(["read", "grep", "find", "ls"]);

const ruleContext = (cwd: string): RuleContext => ({
  cwd,
  home: os.homedir(),
  denyPaths: list(process.env.DAGENT_DENY_PATHS, path.delimiter).map(realish),
  writableRoots: [...writable, os.tmpdir(), "/tmp"].map(realish),
  env: process.env,
  platform: process.platform,
});

function matches(name: string, pattern: string): boolean {
  const re = new RegExp("^" + pattern.split("*").map((s) => s.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*") + "$");
  return re.test(name);
}

function isAllowed(name: string): boolean {
  return !denied.has(name) && allowed.some((p) => matches(name, p));
}

type SandboxManagerType = typeof import("@anthropic-ai/sandbox-runtime").SandboxManager;
let sandboxReady: Promise<SandboxManagerType> | undefined;

/** Start the OS sandbox once per worker; a failure is kept, so bash stays refused. */
function sandbox(): Promise<SandboxManagerType> {
  sandboxReady ??= (async () => {
    const { SandboxManager } = await import("@anthropic-ai/sandbox-runtime");
    if (!SandboxManager.isSupportedPlatform()) throw new Error(`no OS sandbox for ${process.platform}`);
    const deps = SandboxManager.checkDependencies();
    if (deps.errors.length) throw new Error(deps.errors.join("; "));
    for (const dir of [".tmp", ".cache"]) fs.mkdirSync(path.join(scratch, dir), { recursive: true });
    await SandboxManager.initialize(sandboxConfig({
      denyPaths: list(process.env.DAGENT_DENY_PATHS, path.delimiter),
      scratch,
      writable,
      domains: list(process.env.DAGENT_SANDBOX_DOMAINS, ","),
      proxy: process.env.DAGENT_SANDBOX_PROXY || undefined,
    }) as Parameters<SandboxManagerType["initialize"]>[0]);
    return SandboxManager;
  })();
  return sandboxReady;
}

function registerBash(pi: ExtensionAPI): void {
  // Pi resolves the session cwd before the hook runs, so the hook sets the scratch dir.
  const definition = createBashToolDefinition(bashCwd, {
    spawnHook: ({ command, env }) => ({ command, cwd: bashCwd, env: scrubEnv(env) as NodeJS.ProcessEnv }),
  });
  pi.registerTool({
    ...definition,
    async execute(toolCallId, params, signal, onUpdate, ctx) {
      if (execMode !== "bash-sandbox") return definition.execute(toolCallId, params, signal, onUpdate, ctx);
      let manager: SandboxManagerType;
      try {
        manager = await sandbox();
      } catch (error) {
        throw new Error(`bash-sandbox: the OS sandbox is unavailable (${(error as Error).message}); `
          + "the command was not run");
      }
      const commandId = `dagent-${toolCallId}-${Date.now()}`;
      const wrapped = await manager.wrapWithSandbox(params.command, "bash", undefined, signal, { commandId });
      const sandboxed = createBashToolDefinition(bashCwd, {
        spawnHook: ({ env }) => ({ command: wrapped, cwd: bashCwd, env: sandboxEnv(env, scratch) as NodeJS.ProcessEnv }),
      });
      try {
        return await sandboxed.execute(toolCallId, params, signal, onUpdate, ctx);
      } catch (error) {
        // Name what the sandbox refused, so the model does not retry around it.
        const message = manager.annotateStderrWithSandboxFailures(commandId, (error as Error).message);
        throw new Error(message);
      }
    },
  });
}

export default function (pi: ExtensionAPI) {
  const bashEnabled = bashAllowed && (execMode === "bash" || execMode === "bash-sandbox")
    && isAllowed("bash");
  if (bashEnabled) registerBash(pi);

  pi.on("tool_call", async (event, ctx) => {
    const name = event.toolName;
    if (!isAllowed(name)) {
      return { block: true, reason: `tool ${name} is not available in this session (${tier} tier, exec ${execMode})` };
    }
    const input = (event.input ?? {}) as Record<string, unknown>;
    if (PATH_TOOLS.has(name)) {
      if (!fileTools) {
        return { block: true, reason: "file tools are not available in this tier" };
      }
      const raw = typeof input.path === "string" && input.path ? input.path : ".";
      const verdict = checkPathTool(raw, ruleContext(ctx.cwd), readRoots);
      if (verdict.action !== "allow") return { block: true, reason: verdict.reason };
    }
    if (name === "bash") {
      if (!bashEnabled) return { block: true, reason: `bash is not available (exec ${execMode})` };
      const command = typeof input.command === "string" ? input.command : "";
      const verdict = checkBash(command, ruleContext(bashCwd));
      if (verdict.action === "block") return { block: true, reason: `refused: ${verdict.reason}` };
      if (verdict.action === "ask") {
        // Only an operator at the terminal can approve; RPC clients (Discord, schedules,
        // `discord-agent dev ask`) have nobody to ask, so the command is refused there.
        if (ctx.mode !== "tui" || !ctx.hasUI) {
          return { block: true, reason: `needs operator approval at the terminal: ${verdict.reason}` };
        }
        const choice = await ctx.ui.select(
          `discord-agent gate: ${verdict.reason}\n\n  ${command}\n\nRun it?`, ["Block", "Run once"]);
        if (choice !== "Run once") return { block: true, reason: `blocked by the operator: ${verdict.reason}` };
      }
    }
    return undefined;
  });

  pi.registerCommand("agent-tools", {
    description: "Report the tier, exec mode and active tool set (diagnostics)",
    handler: async (_args, ctx) => {
      // MCP servers connect in the background; wait briefly so the report includes them.
      const deadline = Date.now() + 15000;
      let active = pi.getActiveTools();
      while (!active.some((n) => n.startsWith("mcp__")) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 250));
        active = pi.getActiveTools();
      }
      ctx.ui.notify(JSON.stringify({ tier, exec: execMode, fileTools, bash: bashEnabled, active, allowed }), "info");
    },
  });
}
