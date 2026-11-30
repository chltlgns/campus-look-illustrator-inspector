#!/usr/bin/env bash
# 전용 검사 스크립트가 없는 저장소가 쓰는 기본 검사. agent-ops가 그 저장소 폴더에서 실행한다.
#   인자 없음 : main과 달라진 파일만 본다.
#   --full    : 파일 전체를 본다. git 저장소가 아닌 폴더(ao fullcheck가 main을 풀어 놓은 폴더)에서도 돈다.
# 문법만 확인한다. 이 저장소의 테스트나 빌드는 돌리지 않는다. 테스트가 있는 저장소는 checks/<저장소 이름>.sh를 따로 만든다.
set -uo pipefail
in_git=0
if top="$(git rev-parse --show-toplevel 2>/dev/null)"; then cd "$top"; in_git=1; fi

fail=0
bad() { fail=1; echo "✗ $*"; }
tmp_err="$(mktemp)"
trap 'rm -f "$tmp_err"' EXIT

# 파일 이름은 NUL로 끊어 읽는다. 한글이나 공백이 든 경로도 그대로 온다.
list_files() {
  if [ "${1:-}" = "--full" ]; then
    if [ "$in_git" = 1 ]; then git ls-files -z
    else find . -type f -not -path './.git/*' -not -path '*/node_modules/*' -not -path '*/.venv/*' -print0; fi
  else
    { git diff --name-only -z origin/main...HEAD 2>/dev/null; git diff --name-only -z HEAD 2>/dev/null; git ls-files -z --others --exclude-standard 2>/dev/null; }
  fi
}

if [ "${1:-}" != "--full" ]; then
  if [ "$in_git" != 1 ]; then echo "✗ git 저장소가 아닌 곳에서는 --full로만 돌릴 수 있습니다."; exit 2; fi
  # 합치다 남은 충돌 표시와 공백 오류.
  if ! out="$(git diff --check origin/main...HEAD 2>&1)"; then bad "충돌 표시나 공백 오류가 있습니다:"; echo "$out" | head -20; fi
fi

count=0
skipped=""
declare -A seen=()
while IFS= read -r -d '' f; do
  [ -z "$f" ] && continue
  [ -n "${seen[$f]:-}" ] && continue
  seen[$f]=1
  [ -f "$f" ] || continue
  kind="$f"
  case "$f" in
    *.*) ;;
    *)  # 확장자가 없는 실행 파일(bin/도구 같은 것)은 첫 줄이 가리키는 언어로 본다.
      case "$(head -c 200 "$f" 2>/dev/null | head -n 1)" in
        '#!'*python*) kind="$f.py" ;;
        '#!'*node*) kind="$f.js" ;;
        '#!'*sh*) kind="$f.sh" ;;
      esac ;;
  esac
  case "$kind" in
    *.py)
      # compile은 파이썬이 실행 전에 거부하는 오류(반복문 밖의 break 등)까지 잡고, py_compile과 달리 __pycache__를 남기지 않는다.
      count=$((count + 1)); python3 -c "import sys; compile(open(sys.argv[1], encoding='utf-8-sig').read(), sys.argv[1], 'exec')" "$f" 2>"$tmp_err" || { bad "파이썬 문법 오류: $f"; tail -4 "$tmp_err"; } ;;
    *.js|*.cjs|*.mjs)
      if command -v node >/dev/null 2>&1; then
        count=$((count + 1)); node --check "$f" 2>"$tmp_err" || { bad "자바스크립트 문법 오류: $f"; head -5 "$tmp_err"; }
      fi ;;
    tsconfig*.json|*/tsconfig*.json|jsconfig*.json|*/jsconfig*.json|.vscode/*.json|*/.vscode/*.json|*devcontainer.json|*.jsonc)
      ;;   # 주석과 끝의 쉼표를 허용하는 설정 파일이다. 표준 JSON으로 읽으면 멀쩡한 파일이 걸린다.
    *.json)
      count=$((count + 1)); python3 -c "
import json, sys
def no(x): raise ValueError('JSON에 없는 값: ' + x)   # NaN, Infinity는 파이썬만 읽고 다른 도구는 거부한다.
json.load(open(sys.argv[1], encoding='utf-8-sig'), parse_constant=no)" "$f" 2>"$tmp_err" || { bad "JSON 형식 오류: $f"; tail -1 "$tmp_err"; } ;;
    *.sh)
      # 첫 줄이 가리키는 셸의 문법으로 본다. #!/bin/sh 스크립트를 bash로 보면 sh에서 깨지는 문법(배열 등)을 놓친다.
      shell=bash
      case "$(head -n 1 "$f" 2>/dev/null)" in
        '#!'*bash*) shell=bash ;;
        '#!'*zsh*) shell=zsh ;;
        '#!'*/sh|'#!'*/sh\ *|'#!'*'env sh'*|'#!'*dash*) shell=sh ;;
      esac
      if command -v "$shell" >/dev/null 2>&1; then
        count=$((count + 1)); "$shell" -n "$f" 2>"$tmp_err" || { bad "셸 스크립트 문법 오류($shell): $f"; head -5 "$tmp_err"; }
      else
        skipped="$skipped $f($shell 없음)"
      fi ;;
  esac
done < <(list_files "${1:-}")

[ -n "$skipped" ] && echo "⚠ 문법을 확인하지 못한 파일(그 셸이 이 기기에 없음):$skipped"
echo "기본 검사: 파일 ${count}개의 문법을 확인했습니다. 이 저장소의 테스트는 돌리지 않았습니다(전용 검사 스크립트 없음)."
[ "$fail" = 0 ] && echo "기본 검사 통과" || echo "기본 검사 실패"
exit "$fail"
