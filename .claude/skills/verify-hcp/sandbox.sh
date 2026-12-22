#!/bin/sh
# Seed a throwaway sandbox of synthetic harness stores, or remove one.
#   sandbox.sh            -> creates a sandbox, prints SANDBOX=<dir>
#   sandbox.sh --clean D  -> removes D (only a dir this script created)
set -eu
repo=$(cd "$(dirname "$0")/../../.." && pwd)
if [ "${1:-}" = "--clean" ]; then
  d=${2:?usage: sandbox.sh --clean DIR}
  [ -f "$d/.hcp-sandbox" ] || { echo "refusing: $d was not made by sandbox.sh" >&2; exit 2; }
  rm -rf "$d"
  echo "removed $d"
  exit 0
fi
d=$(mktemp -d "${TMPDIR:-/tmp}/hcp-verify.XXXXXX")
touch "$d/.hcp-sandbox"
PYTHONPATH="$repo/src:$repo" python3 -m tests.fixtures seed "$d" >/dev/null
cat > "$d/env.sh" <<ENV
export HOME="$d/home"
export CLAUDE_CONFIG_DIR="$d/home/.claude"
export CODEX_HOME="$d/home/.codex"
export GEMINI_CLI_HOME="$d/home"
export OPENCODE_DATA_DIR="$d/home/.local/share/opencode"
export CURSOR_DATA_DIR="$d/home/.config/Cursor"
export ANTIGRAVITY_DATA_DIR="$d/home/.gemini/antigravity-cli"
export DEVIN_DATA_DIR="$d/home/.local/share/devin/cli"
export CLINE_DATA_DIR="$d/home/.cline/data"
export ROO_DATA_DIR="$d/home/.config/Code/User/globalStorage/rooveterinaryinc.roo-cline"
export PI_CODING_AGENT_DIR="$d/home/.pi/agent"
unset PI_CODING_AGENT_SESSION_DIR AIDER_CHAT_HISTORY_FILE HCP_CONTEXT_WINDOW
export SANDBOX="$d"
export PATH="$d/bin:\$PATH"
ENV
mkdir -p "$d/evidence" "$d/bin"
printf '#!/bin/sh\nPYTHONPATH="%s/src" exec python3 -m hcp "$@"\n' "$repo" > "$d/bin/hcpx"
chmod +x "$d/bin/hcpx"
echo "SANDBOX=$d"
