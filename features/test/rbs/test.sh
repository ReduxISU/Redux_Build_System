#!/usr/bin/env bash
set -e

source dev-container-features-test-lib

check "rbs on PATH" bash -c "command -v rbs"
check "rbs reports a version" bash -c "rbs --version"
check "operations are registered" bash -c "rbs --help | grep -q integration-test"
check "dependencies match rbs's uv.lock" /usr/local/share/uv/tools/redux-build/bin/python -c "
import importlib.metadata as md
pins = [l.split(';')[0].strip() for l in open('/usr/local/share/uv/tools/redux-build/constraints.txt') if '==' in l]
wrong = []
for pin in pins:
    name, version = pin.split('==')
    try:
        if md.version(name) != version: wrong.append(f'{name} {md.version(name)} != {version}')
    except md.PackageNotFoundError:
        pass  # a pin for another platform (colorama on Windows)
assert 'typer' in ' '.join(pins) and not wrong, wrong
"
check "runs as the non-root user" bash -c "[ \"\$(id -u)\" -ne 0 ] && rbs --version"

reportResults
