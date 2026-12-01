/**
 * Policy for exec mode bash-sandbox, as a @anthropic-ai/sandbox-runtime config.
 * Pure (no sandbox-runtime import) so tests can check it without starting proxies.
 *
 *  - reads: everything except the credential paths (the same list the gate uses);
 *  - writes: only the scratch directory and writable workspaces (plus the runtime's
 *    own temp dir);
 *  - network: an allowlist (PyPI by default), never asking, no local ports, so the
 *    sandbox cannot reach the tools service, SSH hosts or local tunnels.
 */
import * as path from "node:path";
import { scrubEnv } from "./rules.ts";

export const DEFAULT_DOMAINS = ["pypi.org", "files.pythonhosted.org"];

export interface SandboxPolicy {
  denyPaths: string[];
  scratch: string;
  /** Writable directories besides scratch (a bound workspace marked writable). */
  writable?: string[];
  /** Extra allowed domains (DAGENT_SANDBOX_DOMAINS). */
  domains?: string[];
  /** Upstream proxy the sandbox's own proxy chains through (DAGENT_SANDBOX_PROXY). */
  proxy?: string;
}

export function sandboxConfig(policy: SandboxPolicy) {
  const network: Record<string, unknown> = {
    allowedDomains: [...new Set([...DEFAULT_DOMAINS, ...(policy.domains ?? [])])],
    deniedDomains: [],
    strictAllowlist: true,
    allowLocalBinding: false,
  };
  if (policy.proxy) {
    network.parentProxy = { http: policy.proxy, https: policy.proxy, noProxy: "" };
  }
  return {
    network,
    filesystem: {
      denyRead: policy.denyPaths,
      allowRead: [],
      allowWrite: [...new Set([policy.scratch, ...(policy.writable ?? [])])],
      denyWrite: [],
    },
  };
}

/** Environment of a sandboxed command: scrubbed, with caches and temp files in scratch. */
export function sandboxEnv(env: Record<string, string | undefined>, scratch: string) {
  const cache = path.join(scratch, ".cache");
  return {
    ...scrubEnv(env),
    TMPDIR: path.join(scratch, ".tmp"),
    XDG_CACHE_HOME: cache,
    UV_CACHE_DIR: path.join(cache, "uv"),
    PIP_CACHE_DIR: path.join(cache, "pip"),
    MPLCONFIGDIR: path.join(cache, "matplotlib"),
    PYTHONDONTWRITEBYTECODE: "1",
  };
}
