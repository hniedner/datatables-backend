#!/usr/bin/env bash
# From https://github.com/hniedner/ai-coding-guide, tag v2026.12.4, whose Setup A5 names what the scan cannot see.
# scripts/gate/secrets.sh <base> <head>: scan the added lines and the commit messages of base..head.
# scripts/gate/secrets.sh --all: the same for the whole history of every branch and tag. Run it once on old code.
# Two passes. As text, gitleaks also sees the commit messages. In its git mode it knows the file names,
# which some rules need. The rules are those of gitleaks and one more, in secrets.toml.
set -euo pipefail
found=0 options=(--config scripts/gate/secrets.toml --ignore-gitleaks-allow --redact --no-banner)
if [ "$1" = --all ]; then commits=--all; options+=(--verbose); else commits="$1..$2"; fi # the whole history: say where
if [ "$(git rev-parse --is-shallow-repository)" != false ]; then
  echo "secrets: this clone does not hold the whole history: could not check" >&2; exit 2
fi
count=$(git rev-list --count "$commits" --)
if [ "$count" -eq 0 ]; then
  echo "secrets: no commit in $commits: could not check" >&2; exit 2
fi
for file in .gitleaksignore .gitleaks.toml; do
  if [ -e "$file" ]; then echo "secrets: $file is not allowed: it can empty the rules" >&2; exit 1; fi
done
# Your own git settings and replaced commits change what git prints, and then either pass can miss a secret
unset GIT_CONFIG_PARAMETERS # from git -c: it would win over the settings below
export GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null/none
i=${GIT_CONFIG_COUNT:-0}
for setting in format.pretty=medium i18n.logOutputEncoding=none log.showRoot=true log.showSignature=false color.diff=false \
  core.bigFileThreshold=512m; do
  export "GIT_CONFIG_KEY_$i=${setting%%=*}" "GIT_CONFIG_VALUE_$i=${setting#*=}" GIT_CONFIG_COUNT=$((i += 1))
done
show=(--no-textconv --no-ext-diff --diff-merges=first-parent)
# In front, zeros: gitleaks skips a whole text if a word at the right place makes it look like an archive.
# The numbers of commits go: beside some words the scanner takes one for a token. GitHub writes the line with Merge
{ printf '%040000d\n\n' 0; git log --patch --text -U0 --output-indicator-new=' ' "${show[@]}" "$commits" --; } |
  LC_ALL=C sed -e '/^-/d' -e '/^@@/d' -e 's/^commit .*/commit/' -e 's/^    Merge [0-9a-f]\{40\} into [0-9a-f]\{40\}$/    Merge/' |
  gitleaks stdin "${options[@]}" || found=1
# Without --no-renames, a file that only gets a new name would not be read, although its new type can have rules of its own
report=$(gitleaks git --log-opts="${show[*]} --no-renames $commits" "${options[@]}" . 2>&1) || found=1
printf '%s\n' "$report"
case $report in *"stderr is not empty"*) # gitleaks then scans nothing, and exits with 0
  echo "secrets: git gave a warning, see above: could not check" >&2; exit 2 ;; esac
if [ "$found" -ne 0 ]; then echo "secrets: a scan found something or could not run, see above. This shows where:" \
  "bash scripts/gate/secrets.sh --all" >&2; exit 1; fi
echo "secrets: $count commit(s) scanned twice. That does not mean that no secret is there: Setup A5 names the limits"
