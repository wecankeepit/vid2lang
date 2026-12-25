#!/usr/bin/env bash
# Run a command with a JDK 21 or newer on PATH.
#
# The Firebase emulators need Java, and firebase-tools 15 will refuse anything older than
# 21 — it already warns on every run. Homebrew's openjdk@21 is keg-only, so it is installed
# but not the default `java`, and registering it system-wide needs sudo. Rather than depend
# on a machine-wide change, resolve a suitable JDK here and hand it to the command.
set -euo pipefail

major_version_of() {
  "$1" -version 2>&1 | head -1 | sed -E 's/^[^"]*"([0-9]+).*$/\1/'
}

candidates=()
[[ -n "${JAVA_HOME:-}" && -x "${JAVA_HOME}/bin/java" ]] && candidates+=("${JAVA_HOME}/bin/java")
if [[ -x /usr/libexec/java_home ]]; then
  registered=$(/usr/libexec/java_home -v 21 2>/dev/null || true)
  [[ -n "$registered" ]] && candidates+=("${registered}/bin/java")
fi
for prefix in \
  /opt/homebrew/opt/openjdk@21 \
  /usr/local/opt/openjdk@21 \
  /opt/homebrew/opt/openjdk \
  /usr/lib/jvm/java-21-openjdk \
  /usr/lib/jvm/java-21-openjdk-amd64
do
  [[ -x "${prefix}/bin/java" ]] && candidates+=("${prefix}/bin/java")
done
if command -v java >/dev/null 2>&1; then candidates+=("$(command -v java)"); fi

for java in "${candidates[@]}"; do
  [[ -x "$java" ]] || continue
  version=$(major_version_of "$java")
  [[ "$version" =~ ^[0-9]+$ ]] || continue
  if (( version >= 21 )); then
    JAVA_HOME=$(cd "$(dirname "$java")/.." && pwd)
    export JAVA_HOME
    export PATH="${JAVA_HOME}/bin:${PATH}"
    exec "$@"
  fi
done

echo "with-jdk21: no JDK 21 or newer found. Install one with: brew install openjdk@21" >&2
echo "with-jdk21: running anyway with whatever java is on PATH." >&2
exec "$@"
