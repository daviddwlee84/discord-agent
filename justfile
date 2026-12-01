# discord-agent. Settings and state live in $DAGENT_HOME (default ~/.local/state/discord-agent).

default:
    @just --list

# Install the pinned Pi runtime and the Python dependencies
setup:
    npm ci
    uv sync

# Create or check the instance directory (keys, admin token, sample configs)
init:
    uv run discord-agent setup

# Run the daemon and the tools service (foreground)
run what="all":
    uv run discord-agent run {{what}}

doctor:
    uv run discord-agent doctor

# The agent in Pi's terminal UI: just pi private
pi tier profile="research":
    uv run discord-agent dev pi {{tier}} --profile {{profile}}

ask tier question:
    uv run discord-agent dev ask {{tier}} "{{question}}"

test:
    uv run pytest -q

lint:
    uv run ruff check src tests examples

# Regenerate the admin API document (and the Go client types)
openapi:
    uv run discord-agent openapi
    cd lazy && go generate ./...

# Fail when the committed OpenAPI document is out of date
openapi-check:
    uv run discord-agent openapi --output /tmp/dagent-openapi.json
    diff -u api/openapi.v1.json /tmp/dagent-openapi.json

# The Go management tool
lazy-build:
    cd lazy && go build -o bin/lazydcagent ./cmd/lazydcagent

lazy-test:
    cd lazy && go vet ./... && go test ./...

# Scan the working tree and history for secrets
leaks:
    gitleaks git --no-banner .
    gitleaks dir --no-banner .

# Documentation site (Zensical)
docs-build:
    uv run --locked --group docs zensical build --strict
    uv run --locked --group docs python scripts/check-docs-site.py

docs-serve port="8000" host="127.0.0.1":
    uv run --locked --group docs zensical serve --dev-addr "{{host}}:{{port}}"
