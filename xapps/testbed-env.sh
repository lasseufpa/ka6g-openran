#!/bin/bash
#
# Shared helpers for the xApp build/install scripts (`update.sh`).
#
# Those scripts live in the xApp repositories (submodules), so nothing in them
# may hardcode one site's registry or database: an image tag, a push target and
# a descriptor's `image.registry` are all properties of the *testbed*, stated
# once in testbed.yaml.  Reading them from there through the runner keeps one
# implementation of "where is the registry" and one of "which registry/influx
# does a descriptor carry" -- the same code `runner apply` uses.
#
# Usage, from an xApp directory:
#
#   source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/xapps/testbed-env.sh"
#   registry="$(testbed_registry)"
#   testbed_runner descriptor hw-python > "$descriptor"
#
# Knobs:
#   TESTBED_CONFIG  path to the testbed description (default: <root>/testbed.yaml,
#                   falling back to testbed.example.yaml with a warning)
#   TESTBED_PYTHON  interpreter to run the runner with (default: <root>/.venv)

TESTBED_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export TESTBED_ROOT

if [ -z "${TESTBED_CONFIG:-}" ]; then
    if [ -f "$TESTBED_ROOT/testbed.yaml" ]; then
        TESTBED_CONFIG="$TESTBED_ROOT/testbed.yaml"
    else
        TESTBED_CONFIG="$TESTBED_ROOT/testbed.example.yaml"
        echo "warning: $TESTBED_ROOT/testbed.yaml not found; using testbed.example.yaml" >&2
    fi
fi
if [ ! -f "$TESTBED_CONFIG" ]; then
    echo "error: testbed config not found: $TESTBED_CONFIG" >&2
    echo "       copy testbed.example.yaml to testbed.yaml, or set TESTBED_CONFIG" >&2
    return 1 2>/dev/null || exit 1
fi
export TESTBED_CONFIG

if [ -z "${TESTBED_PYTHON:-}" ]; then
    if [ -x "$TESTBED_ROOT/.venv/bin/python" ]; then
        TESTBED_PYTHON="$TESTBED_ROOT/.venv/bin/python"
    else
        TESTBED_PYTHON="python3"
    fi
fi
export TESTBED_PYTHON

# testbed_runner <args...> -- the runner, against the resolved config.
testbed_runner() {
    ( cd "$TESTBED_ROOT" && "$TESTBED_PYTHON" -m runner --config "$TESTBED_CONFIG" "$@" )
}

# testbed_registry -- cluster.registry, e.g. 10.10.61.41:32000.
testbed_registry() {
    testbed_runner registry
}
