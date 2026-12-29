#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
"$PY" - <<'PYEOF' | while IFS=$'\t' read -r name color; do
from orca_factory.labels import LABEL_COLORS
for name, color in sorted(LABEL_COLORS.items()):
    print(f"{name}\t{color}")
PYEOF
  gh label create "$name" --color "$color" --force >/dev/null
  echo "synced $name"
done
