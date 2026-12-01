/**
 * Pure rules behind extensions/gate.ts: path checks for the file tools, command
 * checks for bash, and the environment scrub for bash children. No Pi imports, so
 * `node --test tests/ts/` can exercise them directly.
 *
 * These rules are defense in depth. For bash-sandbox the OS sandbox is the boundary;
 * for unsandboxed bash (terminal only) they make the agent ask the operator before
 * commands that reach other machines, change services or publish, and they refuse
 * credential reads outright. A determined script can still evade text rules
 * (encoding, interpreters), which is why bash outside the terminal is never
 * unsandboxed.
 */
import * as fs from "node:fs";
import * as path from "node:path";

export type Verdict =
  | { action: "allow" }
  | { action: "ask"; reason: string }
  | { action: "block"; reason: string };

export interface RuleContext {
  /** Directory that relative paths in a command resolve against. */
  cwd: string;
  home: string;
  /** Credential locations, already resolved with realish(). */
  denyPaths: string[];
  /** Directories where deletions are fine (scratch, temp), resolved with realish(). */
  writableRoots: string[];
  /** For $VAR expansion inside paths. */
  env: Record<string, string | undefined>;
  platform: string;
}

const ALLOW: Verdict = { action: "allow" };
const ask = (reason: string): Verdict => ({ action: "ask", reason });
const block = (reason: string): Verdict => ({ action: "block", reason });

const SEVERITY = { allow: 0, ask: 1, block: 2 } as const;

function worst(verdicts: Verdict[]): Verdict {
  let result: Verdict = ALLOW;
  const reasons = new Set<string>();
  for (const v of verdicts) {
    if (v.action === "allow") continue;
    if (SEVERITY[v.action] > SEVERITY[result.action]) {
      result = v;
      reasons.clear();
    }
    if (v.action === result.action) reasons.add(v.reason);
  }
  if (result.action === "allow") return result;
  return { action: result.action, reason: [...reasons].join("; ") };
}

// ---------------------------------------------------------------- paths

/** realpath of the deepest existing ancestor plus the rest, so symlinks cannot dodge a check. */
export function realish(target: string): string {
  let current = path.resolve(target);
  const rest: string[] = [];
  for (;;) {
    try {
      return path.join(fs.realpathSync.native(current), ...rest);
    } catch {
      const parent = path.dirname(current);
      if (parent === current) return path.resolve(target);
      rest.unshift(path.basename(current));
      current = parent;
    }
  }
}

export function within(target: string, root: string): boolean {
  if (target === root) return true;
  return target.startsWith(root.endsWith(path.sep) ? root : root + path.sep);
}

export function expandPath(raw: string, ctx: Pick<RuleContext, "cwd" | "home" | "env">): string {
  let p = raw.replace(/^~(?=\/|$)/, ctx.home);
  p = p.replace(/\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?/g, (match, name: string) =>
    name === "HOME" ? ctx.home : (ctx.env[name] ?? match));
  return path.resolve(ctx.cwd, p);
}

export function deniedRoot(target: string, denyPaths: string[]): string | undefined {
  return denyPaths.find((root) => within(target, root));
}

/** read/grep/find/ls: inside the readable roots and outside every credential path. */
export function checkPathTool(raw: string, ctx: RuleContext, readRoots: string[]): Verdict {
  const target = realish(expandPath(raw || ".", ctx));
  if (deniedRoot(target, ctx.denyPaths)) return block(`credential path: ${raw}`);
  if (!readRoots.some((root) => within(target, root))) {
    return block(`path outside the readable roots: ${raw}`);
  }
  return ALLOW;
}

// ---------------------------------------------------------------- bash lexing

function readParenIn(text: string, open: number): [string, number] {
  const n = text.length;
  let depth = 1;
  let j = open + 1;
  let quote: string | null = null;
  while (j < n && depth > 0) {
    const c = text[j];
    if (quote) {
      if (c === "\\" && quote === '"') j++;
      else if (c === quote) quote = null;
    } else if (c === "'" || c === '"') quote = c;
    else if (c === "\\") j++;
    else if (c === "(") depth++;
    else if (c === ")") depth--;
    j++;
  }
  return [text.slice(open + 1, depth === 0 ? j - 1 : j), j];
}

function readBacktickIn(text: string, start: number): [string, number] {
  const n = text.length;
  let j = start + 1;
  while (j < n && text[j] !== "`") j += text[j] === "\\" ? 2 : 1;
  return [text.slice(start + 1, Math.min(j, n)), j + 1];
}

/** Command substitutions inside text the shell expands (unquoted here-documents). */
function substitutions(text: string): string[] {
  const out: string[] = [];
  for (let j = 0; j < text.length; ) {
    if (text[j] === "\\") j += 2;
    else if (text[j] === "$" && text[j + 1] === "(") {
      const [body, end] = readParenIn(text, j + 1);
      out.push(body);
      j = end;
    } else if (text[j] === "`") {
      const [body, end] = readBacktickIn(text, j);
      out.push(body);
      j = end;
    } else j++;
  }
  return out;
}

export interface Lexed {
  /** Simple commands, each a list of words with quotes removed. */
  segments: string[][];
  /** Bodies of $(...), `...`, <(...), >(...) to analyze as commands of their own. */
  nested: string[];
}

/**
 * A small shell lexer: quotes, escapes, separators (; & | && || newline, subshell
 * parentheses) and command substitutions. It does not expand variables or globs.
 */
export function lex(command: string): Lexed {
  const segments: string[][] = [];
  const nested: string[] = [];
  const n = command.length;
  let seg: string[] = [];
  let tok = "";
  let hasTok = false;

  const pushTok = () => {
    if (hasTok) seg.push(tok);
    tok = "";
    hasTok = false;
  };
  const pushSeg = () => {
    pushTok();
    if (seg.length) segments.push(seg);
    seg = [];
  };
  const readParen = (open: number): [string, number] => readParenIn(command, open);
  const readBacktick = (start: number): [string, number] => readBacktickIn(command, start);
  const heredocs: { delim: string; dash: boolean; quoted: boolean }[] = [];
  const readHeredocBodies = (start: number): number => {
    // `start` is just past the newline that ends the command line holding the <<.
    let j = start;
    for (const doc of heredocs) {
      const lines: string[] = [];
      while (j < n) {
        const nl = command.indexOf("\n", j);
        const end = nl < 0 ? n : nl;
        const line = command.slice(j, end);
        j = end + 1;
        if ((doc.dash ? line.replace(/^\t+/, "") : line) === doc.delim) break;
        lines.push(line);
      }
      if (!doc.quoted) nested.push(...substitutions(lines.join("\n")));
    }
    heredocs.length = 0;
    return j;
  };

  let i = 0;
  while (i < n) {
    const c = command[i];
    if (c === "\\") {
      if (i + 1 < n && command[i + 1] !== "\n") {
        tok += command[i + 1];
        hasTok = true;
      }
      i += 2;
      continue;
    }
    if (c === "'") {
      const end = command.indexOf("'", i + 1);
      const stop = end < 0 ? n : end;
      tok += command.slice(i + 1, stop);
      hasTok = true;
      i = stop + 1;
      continue;
    }
    if (c === '"') {
      let j = i + 1;
      while (j < n && command[j] !== '"') {
        const d = command[j];
        if (d === "\\" && j + 1 < n) {
          tok += command[j + 1];
          j += 2;
        } else if (d === "$" && command[j + 1] === "(") {
          const [body, end] = readParen(j + 1);
          nested.push(body);
          tok += "$(...)";
          j = end;
        } else if (d === "`") {
          const [body, end] = readBacktick(j);
          nested.push(body);
          tok += "$(...)";
          j = end;
        } else {
          tok += d;
          j++;
        }
      }
      hasTok = true;
      i = j + 1;
      continue;
    }
    if ((c === "$" || c === "<" || c === ">") && command[i + 1] === "(") {
      const [body, end] = readParen(i + 1);
      nested.push(body);
      tok += "$(...)";
      hasTok = true;
      i = end;
      continue;
    }
    if (c === "`") {
      const [body, end] = readBacktick(i);
      nested.push(body);
      tok += "$(...)";
      hasTok = true;
      i = end;
      continue;
    }
    if (c === "&" && (command[i - 1] === ">" || command[i - 1] === "<" || command[i + 1] === ">")) {
      tok += c; // 2>&1, &>file: a redirection, not a separator
      hasTok = true;
      i++;
      continue;
    }
    if (c === "<" && command[i + 1] === "<" && command[i + 2] !== "<") {
      // Here-document: its body is data, except substitutions in an unquoted one.
      let j = i + 2;
      const dash = command[j] === "-";
      if (dash) j++;
      while (command[j] === " " || command[j] === "\t") j++;
      let delim = "";
      let quoted = false;
      while (j < n && !/[\s;&|<>()]/.test(command[j])) {
        const d = command[j];
        if (d === "'" || d === '"') {
          quoted = true;
          const end = command.indexOf(d, j + 1);
          const stop = end < 0 ? n : end;
          delim += command.slice(j + 1, stop);
          j = stop + 1;
        } else if (d === "\\") {
          quoted = true;
          delim += command[j + 1] ?? "";
          j += 2;
        } else {
          delim += d;
          j++;
        }
      }
      if (delim) heredocs.push({ delim, dash, quoted });
      i = j;
      continue;
    }
    if (c === "\n" && heredocs.length) {
      pushSeg();
      i = readHeredocBodies(i + 1);
      continue;
    }
    if (c === ";" || c === "&" || c === "|" || c === "\n" || c === "(" || c === ")") {
      pushSeg();
      i++;
      continue;
    }
    if (c === " " || c === "\t" || c === "\r") {
      pushTok();
      i++;
      continue;
    }
    if (c === "#" && !hasTok) {
      const nl = command.indexOf("\n", i);
      i = nl < 0 ? n : nl;
      continue;
    }
    tok += c;
    hasTok = true;
    i++;
  }
  pushSeg();
  return { segments, nested };
}

// ---------------------------------------------------------------- bash rules

const CONTROL_WORDS = new Set([
  "!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
  "case", "esac", "coproc", "time",
]);
const ASSIGNMENT = /^[A-Za-z_][A-Za-z0-9_]*=/;
const REDIRECT = /^(\d*|&)(>>?|<<<?|<|>&|<&|>\||<>)(.*)$/;

interface Wrapper {
  valueFlags?: string[];
  positional?: number;
  assignments?: boolean;
}
const WRAPPERS: Record<string, Wrapper> = {
  sudo: { valueFlags: ["-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"] },
  doas: { valueFlags: ["-u", "-C"] },
  env: { valueFlags: ["-u", "-C", "-S", "--unset", "--chdir"], assignments: true },
  nohup: {},
  command: {},
  builtin: {},
  exec: { valueFlags: ["-a"] },
  nice: { valueFlags: ["-n"] },
  ionice: { valueFlags: ["-c", "-n", "-p"] },
  timeout: { valueFlags: ["-s", "-k", "--signal", "--kill-after"], positional: 1 },
  gtimeout: { valueFlags: ["-s", "-k", "--signal", "--kill-after"], positional: 1 },
  stdbuf: { valueFlags: ["-i", "-o", "-e"] },
  xargs: { valueFlags: ["-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a"] },
  caffeinate: { valueFlags: ["-t", "-w"] },
  watch: { valueFlags: ["-n"] },
  flock: { valueFlags: ["-w", "-E"], positional: 1 },
  chrt: { positional: 1 },
  taskset: { positional: 1 },
  unbuffer: {},
  arch: {},
  strace: { valueFlags: ["-e", "-o", "-p"] },
};
const SHELLS = new Set(["bash", "sh", "zsh", "dash", "ksh", "fish"]);

const ASK_COMMANDS: Record<string, string> = {};
const BLOCK_COMMANDS: Record<string, string> = {};
function category(reason: string, names: string[], table = ASK_COMMANDS): void {
  for (const name of names) table[name] = reason;
}
category("remote access", ["ssh", "scp", "sftp", "rsync", "mosh", "sshpass", "autossh", "sshfs"]);
category("raw network connection", ["telnet", "nc", "ncat", "netcat", "socat"]);
category("service control", ["systemctl", "launchctl", "service", "systemd-run", "loginctl"]);
category("process control", ["kill", "pkill", "killall", "shutdown", "reboot", "halt", "poweroff"]);
category("containers", ["docker", "podman", "nerdctl", "kubectl", "helm", "colima", "limactl"]);
category("privilege escalation", ["sudo", "doas", "su"]);
category("scheduling", ["at", "batch"]);
category("infrastructure or system change", [
  "ansible", "ansible-playbook", "terraform", "tofu", "just", "frpc",
  "tailscale", "wg", "wg-quick", "openvpn", "networksetup", "scutil", "osascript",
]);
category("another agent with the operator's credentials", [
  "pi", "claude", "codex", "opencode", "aider", "gemini",
]);
category("reads stored credentials", [
  "security", "sops", "op", "pass", "gopass", "secret-tool", "vault", "keyring",
], BLOCK_COMMANDS);

const SECRET_PATTERNS: [RegExp, string][] = [
  [/(^|[\s'"=:@/])\.ssh(\/|\b)/, "~/.ssh"],
  [/\bid_(rsa|ed25519|ecdsa|dsa)\b/, "an SSH private key"],
  [/(^|[\s'"=:@/])\.gnupg\b/, "~/.gnupg"],
  [/\.aws\/(credentials|config)\b/, "AWS credentials"],
  [/\btool_hmac_key\b/, "the tool-token key"],
  [/\bauth\.json\b/, "provider auth"],
  [/(^|[\s'"=:@/])\.(netrc|git-credentials)\b/, "stored credentials"],
  [/\.config\/(gh|sops)\b/, "CLI credentials"],
  [/\/proc\/[^/\s]+\/environ\b/, "another process's environment"],
];

function words(segment: string[]): string[] {
  // Drop assignments and redirections (with their targets) from the front and middle.
  const out: string[] = [];
  for (let i = 0; i < segment.length; i++) {
    const w = segment[i];
    if (out.length === 0 && ASSIGNMENT.test(w)) continue;
    const r = REDIRECT.exec(w);
    if (r && (r[1] !== "" || w.startsWith(">") || w.startsWith("<"))) {
      if (r[3] === "") i++; // target is the next word
      continue;
    }
    out.push(w);
  }
  return out;
}

function shortFlags(arg: string): string | null {
  return /^-[A-Za-z]+$/.test(arg) ? arg.slice(1) : null;
}

function unwrap(argv: string[], depth: number, ctx: RuleContext): { argv: string[]; verdicts: Verdict[] } {
  const verdicts: Verdict[] = [];
  let rest = argv;
  for (let guard = 0; guard < 8 && rest.length; guard++) {
    while (rest.length && CONTROL_WORDS.has(rest[0])) rest = rest.slice(1);
    if (!rest.length) break;
    const name = path.basename(rest[0]);
    const wrapper = WRAPPERS[name];
    if (wrapper) {
      if (ASK_COMMANDS[name]) verdicts.push(ask(`${name}: ${ASK_COMMANDS[name]}`));
      let i = 1;
      let positional = wrapper.positional ?? 0;
      while (i < rest.length) {
        const a = rest[i];
        if (a === "--") {
          i++;
          break;
        }
        if (a.startsWith("-")) {
          i += wrapper.valueFlags?.includes(a) ? 2 : 1;
          continue;
        }
        if (wrapper.assignments && ASSIGNMENT.test(a)) {
          i++;
          continue;
        }
        if (positional > 0) {
          positional--;
          i++;
          continue;
        }
        break;
      }
      rest = rest.slice(i);
      continue;
    }
    if (SHELLS.has(name) || name === "eval") {
      let script: string | undefined;
      if (name === "eval") script = rest.slice(1).join(" ");
      else {
        const c = rest.findIndex((a, idx) => idx > 0 && /^-[A-Za-z]*c[A-Za-z]*$/.test(a));
        if (c > 0) script = rest[c + 1];
      }
      if (script !== undefined) verdicts.push(checkCommand(script, ctx, depth + 1));
      return { argv: [], verdicts };
    }
    break;
  }
  return { argv: rest, verdicts };
}

function gitRule(args: string[]): Verdict {
  let i = 0;
  while (i < args.length && args[i].startsWith("-")) {
    i += ["-C", "-c", "--git-dir", "--work-tree", "--namespace"].includes(args[i]) ? 2 : 1;
  }
  const sub = args[i];
  if (sub === "push") return ask("git push publishes commits");
  if (sub === "send-email") return ask("git send-email sends mail");
  if (sub === "credential") return block("git credential reads stored credentials");
  if (sub === "remote" && ["add", "set-url", "remove", "rm", "rename"].includes(args[i + 1])) {
    return ask("git remote changes where pushes go");
  }
  return ALLOW;
}

const GH_READ_VERBS = new Set(["view", "list", "ls", "status", "diff", "checks", "watch"]);
const GH_READ_GROUPS = new Set(["search", "status", "browse", "help", "version", "completion"]);

function ghRule(args: string[]): Verdict {
  const positional: string[] = [];
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (["-R", "--repo", "--hostname", "-q", "--jq", "-t", "--template"].includes(a)) {
      i++;
      continue;
    }
    if (!a.startsWith("-")) positional.push(a);
  }
  const [group, verb] = positional;
  if (group === "auth") {
    if (verb === "token" || args.includes("--show-token") || args.includes("-t")) {
      return block("gh auth token prints a GitHub token");
    }
    return verb === "status" ? ALLOW : ask("gh auth changes GitHub credentials");
  }
  if (group === "api") {
    let method: string | undefined;
    let data = false;
    for (let i = 0; i < args.length; i++) {
      const a = args[i];
      if (a === "-X" || a === "--method") method = args[++i];
      else if (a.startsWith("--method=")) method = a.slice(9);
      else if (/^(-f|-F|--field|--raw-field|--input)$/.test(a) || /^--(raw-)?field=/.test(a)) data = true;
    }
    const writes = method ? method.toUpperCase() !== "GET" : data;
    return writes ? ask("gh api request that is not a GET") : ALLOW;
  }
  if (!group || GH_READ_GROUPS.has(group)) return ALLOW;
  if (verb && GH_READ_VERBS.has(verb)) return ALLOW;
  return ask(`gh ${group}${verb ? " " + verb : ""} may change GitHub state`);
}

function curlRule(args: string[]): Verdict {
  let method: string | undefined;
  let data = false;
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === "-X" || a === "--request") method = args[++i];
    else if (a.startsWith("--request=")) method = a.slice(10);
    else if (/^--(data|data-raw|data-binary|data-urlencode|data-ascii|json|form|form-string|upload-file)(=|$)/.test(a)) {
      data = true;
    } else {
      const flags = shortFlags(a);
      if (flags) {
        if (/[dFT]/.test(flags)) data = true;
        const x = flags.indexOf("X");
        if (x >= 0) method = flags.slice(x + 1) || args[++i];
      }
    }
  }
  const sends = data || (method !== undefined && !["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase()));
  return sends ? ask("curl sends data") : ALLOW;
}

function wgetRule(args: string[]): Verdict {
  for (const a of args) {
    if (/^--(post-data|post-file|body-data|body-file)(=|$)/.test(a)) return ask("wget sends data");
    const m = /^--method=(.+)$/.exec(a);
    if (m && m[1].toUpperCase() !== "GET") return ask("wget sends data");
  }
  return ALLOW;
}

function insideWritable(raw: string, ctx: RuleContext): boolean {
  const target = realish(expandPath(raw, ctx));
  return ctx.writableRoots.some((root) => within(target, root));
}

function rmRule(args: string[], ctx: RuleContext): Verdict {
  let afterDashes = false;
  for (const a of args) {
    if (!afterDashes && a === "--") {
      afterDashes = true;
      continue;
    }
    if (!afterDashes && a.startsWith("-")) continue;
    if (!insideWritable(a, ctx)) return ask("rm outside the scratch directory");
  }
  return ALLOW;
}

function findRule(args: string[], ctx: RuleContext, depth: number): Verdict {
  const verdicts: Verdict[] = [];
  const roots: string[] = [];
  let i = 0;
  while (i < args.length && !args[i].startsWith("-") && args[i] !== "!" && args[i] !== "(") roots.push(args[i++]);
  if (args.includes("-delete") && !(roots.length ? roots : ["."]).every((r) => insideWritable(r, ctx))) {
    verdicts.push(ask("find -delete outside the scratch directory"));
  }
  for (let j = i; j < args.length; j++) {
    if (["-exec", "-execdir", "-ok", "-okdir"].includes(args[j])) {
      const end = args.findIndex((a, k) => k > j && (a === ";" || a === "+"));
      const inner = args.slice(j + 1, end < 0 ? undefined : end);
      verdicts.push(checkWords(inner, ctx, depth + 1));
      if (end > 0) j = end;
    }
  }
  return worst(verdicts);
}

function psRule(args: string[], ctx: RuleContext): Verdict {
  for (const a of args) {
    const bsd = /^[A-Za-z]+$/.test(a) && a.includes("e");
    const flags = shortFlags(a);
    const darwinEnv = ctx.platform === "darwin" && flags !== null && /[eE]/.test(flags);
    if (bsd || darwinEnv) return block("ps with environments shows other processes' secrets");
  }
  return ALLOW;
}

function checkWords(argv: string[], ctx: RuleContext, depth: number): Verdict {
  const unwrapped = unwrap(words(argv), depth, ctx);
  const verdicts = [...unwrapped.verdicts];
  const [first, ...args] = unwrapped.argv;
  if (first === undefined) return worst(verdicts);
  const name = path.basename(first);
  if (BLOCK_COMMANDS[name]) verdicts.push(block(`${name}: ${BLOCK_COMMANDS[name]}`));
  if (ASK_COMMANDS[name]) verdicts.push(ask(`${name}: ${ASK_COMMANDS[name]}`));
  if (name === "git") verdicts.push(gitRule(args));
  if (name === "gh") verdicts.push(ghRule(args));
  if (name === "curl") verdicts.push(curlRule(args));
  if (name === "wget") verdicts.push(wgetRule(args));
  if (name === "rm" || name === "rmdir" || name === "shred" || name === "unlink") verdicts.push(rmRule(args, ctx));
  if (name === "find") verdicts.push(findRule(args, ctx, depth));
  if (name === "ps") verdicts.push(psRule(args, ctx));
  if (name === "crontab" && !(args.length === 1 && args[0] === "-l")) verdicts.push(ask("crontab changes scheduled jobs"));
  return worst(verdicts);
}

function pathWords(word: string): string[] {
  const out = [word];
  const eq = word.indexOf("=");
  if (eq > 0) out.push(word.slice(eq + 1));
  return out.map((w) => w.replace(/^@/, "")).filter((w) => /[/~$]/.test(w) || w.startsWith("."));
}

function checkCommand(command: string, ctx: RuleContext, depth: number): Verdict {
  if (depth > 8) return block("command nesting too deep to check");
  const verdicts: Verdict[] = [];
  for (const [pattern, what] of SECRET_PATTERNS) {
    if (pattern.test(command)) verdicts.push(block(`touches ${what}`));
  }
  const lexed = lex(command);
  for (const segment of lexed.segments) {
    for (const word of segment) {
      for (const candidate of pathWords(word)) {
        const target = realish(expandPath(candidate, ctx));
        if (deniedRoot(target, ctx.denyPaths)) verdicts.push(block(`credential path: ${candidate}`));
      }
    }
    verdicts.push(checkWords(segment, ctx, depth));
  }
  for (const body of lexed.nested) verdicts.push(checkCommand(body, ctx, depth + 1));
  return worst(verdicts);
}

export function checkBash(command: string, ctx: RuleContext): Verdict {
  return checkCommand(command, ctx, 0);
}

// ---------------------------------------------------------------- environment

const SECRET_ENV = /(TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|API_?KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL|HMAC|WEBHOOK|COOKIE)/i;
const DROP_ENV = new Set(["SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "PI_CODING_AGENT_DIR"]);

/** The environment a bash command gets: no tokens, keys or agent sockets. */
export function scrubEnv(env: Record<string, string | undefined>): Record<string, string | undefined> {
  const out: Record<string, string | undefined> = {};
  for (const [key, value] of Object.entries(env)) {
    if (DROP_ENV.has(key) || SECRET_ENV.test(key)) continue;
    out[key] = value;
  }
  return out;
}
