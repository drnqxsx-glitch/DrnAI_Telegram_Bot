#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
if [[ -x "$HOME/bin/drnai" ]]; then
  exec "$HOME/bin/drnai" start
fi
echo "Install the unified DrnAI manager first (see README_FA.md)."
exit 1
