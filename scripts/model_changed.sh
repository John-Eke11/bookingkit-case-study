#!/usr/bin/env bash
# Exits 0 if a file that can change the eval results differs between two commits.
# Usage: scripts/model_changed.sh BASE HEAD
set -euo pipefail

MODEL_PATHS='^(prompts/|llm/|evals/|workflows/(insights|recommend)\.py|core/config\.py|requirements\.txt)'

files="$(git diff --name-only "$1" "$2" 2>/dev/null)" || exit 0
grep -Eq "$MODEL_PATHS" <<<"$files"
