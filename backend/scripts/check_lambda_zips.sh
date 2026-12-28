#!/usr/bin/env bash
# Run from the repository root on Linux ARM64, with Python 3.12.
set -euo pipefail
root=$PWD
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
for kind in api worker; do
  python3.12 -m zipfile -e "$root/infra/dist/$kind.zip" "$stage/$kind"
  (
    cd "$stage/$kind"
    export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
    python3.12 -I "$root/backend/scripts/smoke_lambda.py" "$kind"
    if [[ "$kind" == api ]]; then
      python3.12 -I "$root/backend/scripts/smoke_lambda.py" api --workos
    fi
  )
done
