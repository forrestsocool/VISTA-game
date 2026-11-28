#!/usr/bin/env bash
# Prepare browser cloud-phone support: Playwright and its Chromium runtime.
#
#   bash scripts/env_setup/cloudphone.sh [--dest DIR] [--python PATH] [--no-install]
set -euo pipefail
usage() { sed -n '2,/^[^#]/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
parse_common_args "$@"

install_extras cloudphone
install_chromium

cat <<EOF

Browser cloud-phone support is ready. Point VISTA at a cloud-phone web client:

  .venv/bin/vista --profile cloudphone --backend codex plan \\
    --url https://your-cloud-phone.example/device/123 \\
    --model gpt-5.6-sol --effort max
EOF