#!/usr/bin/env bash
# Install discord-agent from this checkout as systemd user services.
#   deploy/install.sh            copy the code to ~/.local/share/discord-agent and enable units
#   deploy/install.sh --no-start install without starting
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
target="${DAGENT_INSTALL_DIR:-$HOME/.local/share/discord-agent}"
units="$HOME/.config/systemd/user"
mkdir -p "$target" "$units"
git -C "$here" archive HEAD | tar -x -C "$target"
(cd "$target" && uv sync --frozen --no-dev && npm ci --omit=optional)
install -m 0644 "$here"/deploy/systemd/*.service "$units/"
systemctl --user daemon-reload
"$target/.venv/bin/discord-agent" setup --no-npm
if [[ "${1:-}" != "--no-start" ]]; then
  systemctl --user enable --now discord-agent-tools.service discord-agent.service
fi
echo "installed $(git -C "$here" rev-parse --short HEAD) into $target; check with: $target/.venv/bin/discord-agent doctor"
