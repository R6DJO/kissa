#!/usr/bin/env bash
# Временный git-репозиторий для теста скилла git-report.
# Использование: bash tests/make-skill-repo.sh [каталог]
set -e
D="${1:-$(dirname "$0")/../agent-test-repo}"
rm -rf "$D" && mkdir -p "$D" && cd "$D"
git init -q
git config user.email test@test.local
git config user.name Tester
echo "line1" > a.txt && git add -A && git commit -qm "feat: initial structure"
echo "line2" >> a.txt && echo "b" > b.py && git add -A && git commit -qm "feat: add module b"
echo "line3" >> a.txt && git add -A && git commit -qm "fix: edge case in a"
echo "x" >> b.py && git add -A && git commit -qm "docs: note in b"
echo "$D: $(git rev-list --count HEAD) коммита(ов)"
