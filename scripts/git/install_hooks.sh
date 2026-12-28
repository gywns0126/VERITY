#!/usr/bin/env bash
# 이 클론에 커밋 전 비밀값 검사(pre-commit)를 건다.
#
# 왜 설치가 따로 필요한가:
#   git 훅은 저장소 내용으로 따라오지 않는다. 클론마다 훅 폴더에 직접 놓아야 돈다.
#   그래서 검사 본체(scripts/git/secret_scan.py)는 추적하고, 훅 폴더에는 그것을 부르는
#   얇은 껍데기와 본체 사본만 둔다.
#
# 왜 본체 사본까지 두는가:
#   worktree·오래된 브랜치에는 본체가 없을 수 있다. 껍데기가 본체를 못 찾아 조용히
#   통과시키면 검사가 있는 줄만 알고 없는 상태가 된다. 지금 작업 폴더에 본체가 있으면
#   그것을 쓰고, 없으면 훅 폴더의 사본을 쓴다.
#
# 사용:
#   bash scripts/git/install_hooks.sh            # 설치 (다시 실행하면 사본을 새로 고친다)
#   bash scripts/git/install_hooks.sh --check    # 설치 상태만 확인 (바꾸지 않는다)
#
# 제거: 훅 폴더의 pre-commit 과 secret_scan.py 두 파일을 지운다.
set -euo pipefail

MARK="verity-secret-scan"
cd "$(git rev-parse --show-toplevel)"
SRC="scripts/git/secret_scan.py"
[ -f "$SRC" ] || { echo "검사 본체가 없다: $SRC" >&2; exit 1; }

HOOKS="$(git rev-parse --git-path hooks)"
case "$HOOKS" in /*) ;; *) HOOKS="$PWD/$HOOKS" ;; esac
HOOK="$HOOKS/pre-commit"
COPY="$HOOKS/secret_scan.py"

status() {
    if [ ! -e "$HOOK" ]; then echo "미설치: $HOOK 없음"; return 1; fi
    if ! grep -q "$MARK" "$HOOK"; then echo "다른 pre-commit 훅이 있다(이 검사 아님): $HOOK"; return 1; fi
    if [ ! -x "$HOOK" ]; then echo "실행 권한 없음: $HOOK"; return 1; fi
    if [ ! -f "$COPY" ]; then echo "본체 사본 없음: $COPY"; return 1; fi
    if ! cmp -s "$SRC" "$COPY"; then echo "본체 사본이 저장소 판과 다르다 — 다시 설치: $COPY"; return 1; fi
    echo "설치됨: $HOOK (본체 사본 일치)"
}

if [ "${1:-}" = "--check" ]; then status; exit $?; fi
[ $# -eq 0 ] || { echo "알 수 없는 인자: $1" >&2; exit 2; }

if [ -e "$HOOK" ] && ! grep -q "$MARK" "$HOOK"; then
    echo "이미 다른 pre-commit 훅이 있어 덮어쓰지 않는다: $HOOK" >&2
    echo "그 훅 안에서 'python3 scripts/git/secret_scan.py --staged || exit 1' 을 부르게 직접 합친다." >&2
    exit 1
fi

mkdir -p "$HOOKS"
cp "$SRC" "$COPY"
cat > "$HOOK" <<'SH'
#!/bin/sh
# verity-secret-scan — scripts/git/install_hooks.sh 가 설치한다. 직접 고치지 말고 다시 설치한다.
top="$(git rev-parse --show-toplevel 2>/dev/null)" || top=""
scan="$top/scripts/git/secret_scan.py"
if [ -z "$top" ] || [ ! -f "$scan" ]; then
    scan="$(dirname "$0")/secret_scan.py"
fi
exec python3 "$scan" --staged
SH
chmod +x "$HOOK"
status
