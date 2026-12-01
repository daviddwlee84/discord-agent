// Run with `node --test tests/ts/` (Node >= 22.18 strips the types); pytest runs it too.
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { checkBash, checkPathTool, lex, realish, type RuleContext, scrubEnv } from "../../extensions/lib/rules.ts";

const base = realish(fs.mkdtempSync(path.join(os.tmpdir(), "dagent-rules-")));
const home = path.join(base, "home");
const instance = path.join(home, ".local/state/discord-agent");
const scratch = path.join(instance, "scratch/private");
const roots = path.join(base, "roots");
for (const dir of [path.join(home, ".ssh"), path.join(instance, "secrets"), scratch, path.join(roots, "docs")]) {
  fs.mkdirSync(dir, { recursive: true });
}
fs.writeFileSync(path.join(home, ".ssh/id_ed25519"), "key");
fs.symlinkSync(path.join(home, ".ssh"), path.join(roots, "docs/sneaky"));
fs.symlinkSync(path.join(home, ".ssh"), path.join(scratch, "link"));

const ctx: RuleContext = {
  cwd: scratch,
  home,
  denyPaths: [path.join(home, ".ssh"), path.join(home, ".aws"), path.join(instance, "secrets"),
    path.join(instance, "env")].map(realish),
  writableRoots: [scratch, "/tmp"].map(realish),
  env: { DAGENT_HOME: instance, SCRATCH: scratch },
  platform: "darwin",
};

const action = (command: string) => checkBash(command, ctx).action;

test("ordinary research commands run", () => {
  for (const command of [
    "ls -la",
    "grep -rn ssh docs/ | head",
    "git log --oneline -5",
    "gh pr view 3 --json title",
    "gh api repos/o/r/pulls",
    "curl -sS https://example.com/x.json",
    "uv run --with polars python analysis.py > out.csv 2>&1",
    "echo 'kill me' && wc -l < input.txt",
    `rm -rf ${scratch}/out && mkdir out`,
    "rm -f tmp.parquet",
    "python3 - <<'EOF'\nimport polars as pl\n# kill the noise; ssh is not used\nprint(\"ssh\")\nEOF",
    "ps aux | grep python",
  ]) {
    assert.equal(action(command), "allow", command);
  }
});

test("commands that leave the machine or change state need the operator", () => {
  for (const command of [
    "ssh host1 ls",
    "/usr/bin/ssh host1",
    "FOO=1 timeout 5 ssh host1",
    "sudo -u svc systemctl restart x",
    "bash -lc \"rsync -a a host1:b\"",
    "echo $(scp a host1:b)",
    "echo \"`ssh host1 cat x`\"",
    "ls; kill 123",
    "git push origin main",
    "git -C repo push",
    "gh pr create --fill",
    "gh api -X POST repos/o/r/issues",
    "gh api repos/o/r/issues -f title=x",
    "curl -d x https://h",
    "curl -sSX POST https://h",
    "docker ps",
    "rm -rf /data/shared",
    "find /data -name '*.tmp' -delete",
    "find . -exec ssh host1 \\;",
    "printf 'a\\n' | xargs -n1 ssh",
    "cat <<EOF\n$(ssh host1 cat x)\nEOF",
    "cat <<'EOF'\nhello\nEOF\nssh host1",
    "pi -p hi",
    "launchctl list",
    "crontab -r",
  ]) {
    assert.equal(action(command), "ask", command);
  }
});

test("credential reads are refused outright", () => {
  for (const command of [
    "cat ~/.ssh/id_ed25519",
    "cat $HOME/.ssh/config",
    "cat \"${HOME}/.aws/credentials\"",
    `cat ${instance}/secrets/tool_hmac_key`,
    "cat $DAGENT_HOME/env",
    "cat link/id_ed25519",
    "gh auth token",
    "security find-generic-password -w -s x",
    "sops -d secrets.sops.yaml",
    "ps eww",
    "ps -E",
    "cat /proc/1/environ",
    "python3 -c 'print(open(\"/root/.ssh/id_rsa\").read())'",
    "ssh host1 cat .ssh/authorized_keys",
  ]) {
    assert.equal(action(command), "block", command);
  }
});

test("lexer splits commands and keeps quoted text whole", () => {
  const { segments, nested } = lex("a 'b; c' \"d $(e f)\" | g && h # i\nj");
  assert.deepEqual(segments, [["a", "b; c", "d $(...)"], ["g"], ["h"], ["j"]]);
  assert.deepEqual(nested, ["e f"]);
});

test("file tools stay inside the roots and away from credentials", () => {
  const readRoots = [realish(roots)];
  assert.equal(checkPathTool(path.join(roots, "docs"), ctx, readRoots).action, "allow");
  assert.equal(checkPathTool(path.join(base, "elsewhere"), ctx, readRoots).action, "block");
  assert.equal(checkPathTool(path.join(roots, "docs/sneaky/id_ed25519"), ctx, readRoots).action, "block");
  assert.equal(checkPathTool("~/.ssh", ctx, [realish(home)]).action, "block");
});

test("bash children get no tokens, keys or agent sockets", () => {
  const env = scrubEnv({
    PATH: "/bin", HOME: "/h", HTTPS_PROXY: "http://127.0.0.1:1", DAGENT_TOOL_TOKEN: "t",
    SERVICE_ACCOUNT_TOKEN: "g", OPENAI_API_KEY: "k", SSH_AUTH_SOCK: "/s",
    AWS_SECRET_ACCESS_KEY: "a", PI_CODING_AGENT_DIR: "/agent",
  });
  assert.deepEqual(Object.keys(env).sort(), ["HOME", "HTTPS_PROXY", "PATH"]);
});

test("sandbox policy: credential paths unreadable, scratch-only writes, allowlisted network", async () => {
  const { sandboxConfig, sandboxEnv, DEFAULT_DOMAINS } = await import("../../extensions/lib/sandbox.ts");
  const config = sandboxConfig({ denyPaths: ctx.denyPaths, scratch, domains: ["example.org"] });
  assert.deepEqual(config.filesystem.denyRead, ctx.denyPaths);
  assert.deepEqual(config.filesystem.allowWrite, [scratch]);
  assert.deepEqual(config.network.allowedDomains, [...DEFAULT_DOMAINS, "example.org"]);
  assert.equal(config.network.strictAllowlist, true);
  assert.equal(config.network.allowLocalBinding, false);
  assert.equal("parentProxy" in config.network, false);
  const proxied = sandboxConfig({ denyPaths: [], scratch, proxy: "http://127.0.0.1:1" });
  assert.deepEqual(proxied.network.parentProxy, { http: "http://127.0.0.1:1", https: "http://127.0.0.1:1", noProxy: "" });
  const env = sandboxEnv({ PATH: "/bin", GH_TOKEN: "x" }, scratch);
  assert.equal(env.GH_TOKEN, undefined);
  assert.equal(env.UV_CACHE_DIR, path.join(scratch, ".cache", "uv"));
  assert.equal(env.TMPDIR, path.join(scratch, ".tmp"));
});
