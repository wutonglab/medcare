#!/usr/bin/env bash
# Export reviewed code-only runner bundle from HEAD (zero patient data or .git).
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $# == 1 && $1 == /* && ! -e $1 && "$(realpath -m "$1")/" != "$PWD/"* ]]
[[ -z "$(git status --porcelain)" && "$(git branch --show-current)" == main ]]
git archive --format=tar HEAD -- README.md AGENTS.md requirements.txt bin/ scripts/ src/ templates/ docs/ > "$1"
sha256sum "$1"
