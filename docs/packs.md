# Agent packs

A pack turns the generic shell into a specialized agent without forking it. The
instance's `agent.yaml` lists packs; each is a directory with a `pack.yaml`:

```
my-pack/
  pack.yaml
  prompts/persona.md          # system prompt parts
  prompts/tier-{tier}.md      # per tier ({tier}, {surface} are filled in)
  skills/common/<skill>/SKILL.md
  extensions/*.ts             # Pi extensions
  knowledge/<tier>.md         # static knowledge per tier
  locales/en.yaml             # UI text overrides
  denylist.txt                # strings that must never reach lower tiers
  evals/*.yaml                # golden questions
```

## Layering

Later layers win: the built-in core pack, then each pack in `packs:` order, then the
instance `agent.yaml`. Lists of resources (`prompts`, `skills`, `extensions`,
`denylists`) accumulate; `mcp_servers` and `workspaces` merge by name; scalars, `tiers`
and `profiles` replace. Relative paths resolve against the layer that declares them.

```yaml
# pack.yaml
prompts: [prompts/persona.md, "prompts/tier-{tier}.md?"]   # ? = optional
skills: [skills/common]
mcp_servers:
  metrics:
    tiers: [private]
    when_env: METRICS_URL
    url: "${METRICS_URL}"
    secrets: [METRICS_TOKEN]        # passed only to workers of these tiers
    tools: ["query_*"]              # allow list
workspaces:
  site: {root: ~/src/site, writable: false}
branding: {name: Ada}
```

## Tool plugins

Tools of the tools service are Python plugins: a module with `register(api)`.

```python
def register(api) -> None:
    @api.tool("hello_greet", tiers=["public", "team", "private"])
    def hello_greet(claims, name: str, language: str = "en") -> dict:
        """Greet someone by name."""
        return {"greeting": f"Hello, {name}!"}
```

The first argument is the caller's verified token claims (tier, session, server,
channel); the rest become the tool's input schema. Every tool gets the same token check,
result cap, redaction and audit log. `exec_mode="run_python"` marks a tool that executes
code: only sessions started in that exec mode may call it, and no policy can widen it.
`daemon_only=True` hides a tool from workers.

Select plugins in `agent.yaml`:

```yaml
tools:
  plugins: [core.memory, core.clock, core.run_python, my_package.tools, "ep:*"]
```

`ep:*` loads every installed `discord_agent.tools` entry point. Packs can also ship
`discord_agent.knowledge` providers (dynamic knowledge per tier) and
`discord_agent.hooks` post-tool hooks (turn tool results into attachments).

## Example

`examples/packs/hello` has a persona, a skill, a tool plugin package, knowledge, a
locale override and an eval.
