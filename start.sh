#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
if [[ -x "$HOME/bin/drnai" ]]; then
  exec "$HOME/bin/drnai" "${1:-start}"
fi
echo "DrnAI manager is not installed. Install ~/bin/drnai using README_FA.md."
exit 1
