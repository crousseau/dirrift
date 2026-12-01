#!/usr/bin/env bash
# Run the TUI tests against a range of textual releases, one throw-away venv each.
# Needs uv.  Usage: tools/test_textual_versions.sh   (from anywhere in the repo)
set -uo pipefail
cd "$(dirname "$0")/.."                       # the repo root: `-e .` and the test paths are relative

VERSIONS=(0.40.0 0.50.0 0.60.0 0.70.0 0.80.0 0.89.1 1.0.0 1.9.0 \
          2.0.0 2.0.4 2.1.2 3.7.1 4.0.0 5.3.0 6.12.0 7.5.0 8.2.8)
TUI_TESTS=(tests/test_tui_smoke.py tests/test_tui_actions.py)

for v in "${VERSIONS[@]}"; do
    rm -rf /tmp/tv
    uv venv --python 3.11 /tmp/tv -q
    echo "textual==$v" > /tmp/override.txt

    if ! uv pip install --python /tmp/tv/bin/python -q \
            -e ".[dev]" --override /tmp/override.txt > /tmp/install.log 2>&1
    then
        echo "$v  INSTALL-FAIL: $(tail -n1 /tmp/install.log)"
        continue
    fi

    if /tmp/tv/bin/python -m pytest "${TUI_TESTS[@]}" -q > /tmp/test.log 2>&1
    then
        echo "$v  PASS"
    else
        echo "$v  FAIL: $(grep -m1 -E 'Error|assert' /tmp/test.log)"
    fi
done
