#!/usr/bin/env bash
# No network, no files written in the container. Run from any working directory.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
mode=${1:---deployed}
if [[ $# -gt 1 || ( "$mode" != --predeploy && "$mode" != --deployed ) ]]; then
    echo 'FAIL usage: check_openrouter_pin.sh [--predeploy|--deployed]'
    echo 'PIN CHECK: FAIL'
    exit 1
fi
body="$root/ops/letta_patches/check_openrouter_pin_body.py"
if ! pins=$(python3 "$body" --compose-pins "$root/docker-compose.letta.yml"); then
    echo 'PIN CHECK: FAIL'
    exit 1
fi
feed() {
    if [[ "$mode" == --predeploy ]]; then
        cat "$root/ops/letta_patches/hearth_openrouter_pin.py"
        # Publish the piped module for the identical check body below.
        printf '\nimport types\n_p = types.ModuleType("hearth_openrouter_pin")\n_p.__dict__.update(globals())\nsys.modules["hearth_openrouter_pin"] = _p\n'
    fi
    cat "$body"
}
env_args=()
if [[ "$mode" == --predeploy ]]; then
    env_args=(-e "HEARTH_OPENROUTER_PINS=$pins")
fi
# The matrix includes SDK retries; all replies come from MockTransport.
# Hide container startup stderr (including unrelated .pth diagnostics).
if ! feed | timeout 180s docker exec -i "${env_args[@]}" hearth-letta \
        /app/.venv/bin/python -B - "$pins" 2>/dev/null; then
    echo 'FAIL container check unavailable or assertions failed'
    echo 'PIN CHECK: FAIL'
    exit 1
fi
echo 'PIN CHECK: PASS'
