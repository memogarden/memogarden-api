#!/bin/bash
# MemoGarden API Test Runner
#
# Standardized test entrypoint for memogarden-api.
# Usage: ./run_tests.sh [options] [pytest_args...]
#
# Options:
#   -h, --help              Show this help message
#   --format=FORMAT         Output format: textbox (default), plaintext, markdown
#
# Examples:
#   ./run_tests.sh                        # Run all tests with default textbox format
#   ./run_tests.sh --format=markdown      # Markdown output (for agents/logs)
#   ./run_tests.sh --format=plaintext     # Plain text output
#   ./run_tests.sh -xvs                   # Verbose, stop on first failure
#   ./run_tests.sh tests/test_sse.py::test_sse_connection
#   ./run_tests.sh --cov=api --cov-report=term-missing

# ============================================================================
# PROJECT CONFIGURATION
# ============================================================================
# These variables configure the centralized test entrypoint.
# Only change these values - all other logic is in scripts/test_entrypoint.sh
#
# WARNING TO AGENTS: If you need functionality not supported by the test
# entrypoint, DO NOT work around it with ad-hoc bash commands.
# Instead, alert a human that scripts/test_entrypoint.sh needs improvement.
# ============================================================================

# Project name (for display)
export PROJECT_NAME="memogarden-api"

# Python module name for coverage (e.g., "api", "system", "mg_client")
export MODULE_NAME="api"

# Dependency check: Python import to verify (empty = no check)
# After refactor: utils moved to shared package
export DEPENDENCY_CHECK="from system import get_core"

# Optional: Additional environment variables for tests
# export MY_VAR="value"

# ============================================================================
# PARSE SCRIPT OPTIONS
# ============================================================================

# Parse --format before sourcing entrypoint (so entrypoint can use it)
PYTEST_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --format=*)
            export TEST_FORMAT="${1#*=}"
            shift
            ;;
        *)
            PYTEST_ARGS+=("$1")
            shift
            ;;
    esac
done

# ============================================================================
# INVOKE CENTRALIZED ENTRYPOINT
# ============================================================================

# Get this script's directory before changing directories
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# IMPORTANT: Clear any stale VIRTUAL_ENV set by VSCode's Python extension
# The extension may cache interpreter paths that point to non-existent directories
# See: docs/history/test-runner-failure-investigation-2026-02-14.md
unset VIRTUAL_ENV

# Then set VIRTUAL_ENV to the correct project-local .venv path
# This ensures Poetry uses the right virtualenv for this project
# Use SCRIPT_DIR so this works inside and outside devcontainer
export VIRTUAL_ENV="$SCRIPT_DIR/.venv"

# Worktree-aware runner selection (heal 2026-11-30 — worktrees previously
# could not run the standard runner at all, forcing ad-hoc pytest):
#   - Main checkout (two-level workspace layout): local .venv + ../scripts
#     entrypoint, exactly as before.
#   - Worktree (.git is a file): no scripts/ and usually no .venv — use
#     the PRIMARY checkout's Poetry venv + entrypoint, with THIS worktree
#     first on PYTHONPATH so pytest runs worktree code (no poetry install
#     per worktree; the all-editables venv supplies the dependencies).
#     Note: for a worktree of a repo whose tests also import UNMODIFIED
#     siblings, the venv's editables supply them from the primary
#     checkouts; joint-modification runs still use explicit PYTHONPATH.
if [ -f "$SCRIPT_DIR/.git" ]; then
    PRIMARY="$(dirname "$(git -C "$SCRIPT_DIR" rev-parse --path-format=absolute --git-common-dir)")"
    export VIRTUAL_ENV="$PRIMARY/.venv"
    export PYTHONPATH="$SCRIPT_DIR${PYTHONPATH:+:$PYTHONPATH}"
    ENTRYPOINT="$HOME/memogarden/scripts/test_entrypoint.sh"
else
    export VIRTUAL_ENV="$SCRIPT_DIR/.venv"
    ENTRYPOINT="$SCRIPT_DIR/../scripts/test_entrypoint.sh"
fi
if [ ! -f "$ENTRYPOINT" ]; then
    echo "ERROR: cannot locate scripts/test_entrypoint.sh at $ENTRYPOINT" >&2
    exit 1
fi

# Change to subproject directory before calling entrypoint
# This ensures poetry finds the correct pyproject.toml
cd "$SCRIPT_DIR"

# Call the centralized test entrypoint with all arguments
exec "$ENTRYPOINT" "${PYTEST_ARGS[@]}"
