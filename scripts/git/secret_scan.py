#!/usr/bin/env python3
"""비밀값이 커밋에 들어가는 것을 막는다 (git pre-commit · 수동 점검 겸용).

## 왜 (2026-12-28)

이 저장소는 PUBLIC 이다. 한 번 올라간 값은 지워도 이력·캐시·포크에 남는다.
그런데 커밋 전에 이를 걸러 주는 기계 장치가 0개였다 — `.gitignore` 가 유일한 방어선이고
`git add -f` 한 번, 또는 값을 코드·데이터 파일에 옮겨 적는 한 줄이면 뚫린다.

## 무엇을 보는가 — 세 겹

1. **파일 이름** — `.env` 계열(예시 파일 제외) · SSH 개인 열쇠 · 열쇠 보관 파일 · `.codex/config.toml`
2. **값 형식** — 개인 열쇠 블록, 공급자 접두어가 있는 키, 봇 토큰, JWT, 주소에 든 비밀번호
3. **로컬 값 대조** — 이 컴퓨터의 `.env` 계열 파일을 직접 읽어, 그 실제 값이 추가된 줄에
   들어 있는지 본다. 접두어가 없는 키(DART·KOSIS·공공데이터·KIS 등)는 2번으로 못 잡는다.
   3번이 그 구멍을 메운다. 환경 파일이 없는 곳(CI·새 클론)에서는 3번을 건너뛰고 그 사실을 알린다.

## 출력 규율

값은 어디에도 찍지 않는다. 경로 · 줄 번호 · 규칙 이름 · 환경 변수 이름만 낸다.

## 한계 (알고 쓴다)

- 추가된 **글자 줄**만 본다. 이진 파일 내용은 보지 않는다(이름 규칙만 적용).
- 환경 파일은 저장소 최상위와 그 바로 아래 폴더까지만 찾는다.
- 2번은 형식이 알려진 것만 잡는다. 형식이 없는 값은 3번에 기대므로, 환경 파일에 없는 값은 못 잡는다.
- `git commit --no-verify` 는 이 검사를 건너뛴다.

## 사용

    python3 scripts/git/secret_scan.py                  # 스테이징된 변경 (훅이 부르는 꼴)
    python3 scripts/git/secret_scan.py --rev-range origin/main..HEAD
    python3 scripts/git/secret_scan.py --tree           # 추적 중인 파일 전체
    python3 scripts/git/secret_scan.py --list-sources   # 어떤 환경 파일·변수를 대조하는지(이름만)

설치 = `bash scripts/git/install_hooks.sh` (클론마다 1회).
형식 규칙의 예외 = 그 줄에 `secret-scan:allow` 를 적는다. 이름·로컬 값 규칙에는 예외가 없다.
종료 코드: 0 = 통과 · 1 = 발견 · 2 = 검사 자체가 실패.
"""
from __future__ import annotations

import argparse
import base64
import functools
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Callable, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

ALLOW_MARKER = "secret-scan:allow"
COMMIT_MARK = "\x01commit "
CHUNK_LINES = 4000
TREE_BLOCK_BYTES = 8 * 1024 * 1024
MAX_REPORT = 40


class Finding(NamedTuple):
    path: str
    line: int          # 0 = 파일 이름 자체가 문제
    rule: str
    commit: str = ""   # --rev-range 일 때만 채운다


# ── 1. 파일 이름 ──────────────────────────────────────────────

_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SSH_KEY_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
_KEYSTORE_SUFFIXES = (".p12", ".pfx", ".jks", ".keystore")


def _is_env_name(base: str) -> bool:
    low = base.lower()
    return low == ".env" or low.startswith(".env.")


def forbidden_name(path: str) -> Optional[str]:
    """커밋되면 안 되는 파일 이름이면 사유, 아니면 None."""
    base = path.rsplit("/", 1)[-1]
    low = base.lower()
    if _is_env_name(base) and not low.endswith(_EXAMPLE_SUFFIXES):
        return "환경 파일(예시 파일이 아님)"
    if low in _SSH_KEY_NAMES:
        return "SSH 개인 열쇠 파일"
    if low.endswith(_KEYSTORE_SUFFIXES):
        return "열쇠 보관 파일"
    if path == ".codex/config.toml" or path.endswith("/.codex/config.toml"):
        return "Codex 인증 설정 파일"
    return None


# ── 2. 값 형식 ────────────────────────────────────────────────
#
# 🚨 규칙은 전부 **고정 글자로 시작**한다. 앞 경계 검사는 그 글자 뒤에 둔다
#    (`sk-(?<![A-Za-z0-9-]sk-)`). 경계 검사를 맨 앞에 두면 정규식 엔진이 글자마다 경계부터
#    따져서, 추적 파일 전체(2.6GB) 검사에 11분이 걸렸다(2026-12-28 실측). 고정 글자로
#    시작하면 엔진이 그 글자만 찾아 건너뛴다.

_PLACEHOLDER_PW_RE = re.compile(
    r"(?i)password|passwd|changeme|example|secret|your|xxxx|redacted|\*\*\*|[<>{}]|\$\{?[A-Za-z_]")
_EXAMPLE_HOST_RE = re.compile(
    r"(?i)^(?:localhost|127\.0\.0\.1|0\.0\.0\.0|host|hostname|db|.*\.(?:local|test|example|invalid)"
    r"|example\.(?:com|org|net))$")
# 환경 파일 값 분류용(짧은 글에만 쓴다). 줄 검사에는 아래 _RULES 의 `://` 시작 꼴을 쓴다.
_URL_CRED_RE = re.compile(r"[a-z][a-z0-9+.-]{1,20}://([^\s/:@'\"<>]{1,64}):([^\s/@'\"<>]{8,128})@([A-Za-z0-9.-]+)")
_TELEGRAM_LEFT_RE = re.compile(r"(?:^|[^0-9A-Za-z])[0-9]{8,10}$")
_SCHEME_LEFT_RE = re.compile(r"[a-z][a-z0-9+.-]{1,20}$")


def _jwt_rule(payload_b64: str) -> Optional[str]:
    """JWT 면 규칙 이름. 공개용(anon)·로컬 데모 키·JWT 가 아닌 것은 None."""
    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    role = payload.get("role")
    if role == "anon" or payload.get("iss") == "supabase-demo":
        return None
    return "JWT (service_role)" if role == "service_role" else "JWT"


def _check_jwt(m, _text: str) -> Optional[str]:
    return _jwt_rule(m.group(1))


def _check_telegram(m, text: str) -> Optional[str]:
    # 콜론 앞이 `숫자 8~10자리`이고 그 앞이 글자·숫자가 아니어야 한다
    return "텔레그램 봇 토큰" if _TELEGRAM_LEFT_RE.search(text[max(0, m.start() - 11):m.start()]) else None


def _check_url_cred(m, text: str) -> Optional[str]:
    if not _SCHEME_LEFT_RE.search(text[max(0, m.start() - 21):m.start()]):
        return None
    if _PLACEHOLDER_PW_RE.search(m.group(2)) or _EXAMPLE_HOST_RE.match(m.group(3)):
        return None
    return "주소에 든 비밀번호"


# (이름, 정규식, 추가 확인). 추가 확인이 있으면 그 함수가 돌려준 이름을 쓴다(None = 해당 없음).
_RULES = tuple((name, re.compile(src), check) for name, src, check in (
    ("개인 열쇠 블록", r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----", None),
    ("Anthropic API 키", r"sk-ant-(?<![A-Za-z0-9]sk-ant-)[A-Za-z0-9_-]{24,}", None),
    ("OpenAI 계열 API 키",
     r"sk-(?<![A-Za-z0-9-]sk-)(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{32,}|[A-Za-z0-9]{32,}(?![A-Za-z0-9]))", None),
    ("Perplexity API 키", r"pplx-(?<![A-Za-z0-9]pplx-)[A-Za-z0-9]{32,}", None),
    ("Google API 키", r"AIza(?<![A-Za-z0-9_-]AIza)[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])", None),
    ("GitHub 토큰", r"g(?<![A-Za-z0-9]g)(?:h[pousr]_[A-Za-z0-9]{36,}|ithub_pat_[A-Za-z0-9_]{50,})", None),
    ("AWS 액세스 키", r"A(?<![A-Z0-9]A)[KS]IA[0-9A-Z]{16}(?![A-Z0-9])", None),
    ("Supabase 비밀 키", r"sb(?<![A-Za-z0-9]sb)(?:_secret_[A-Za-z0-9_-]{20,}|p_[a-f0-9]{40})", None),
    ("텔레그램 봇 토큰", r":[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])", _check_telegram),
    ("JWT", r"eyJ(?<![A-Za-z0-9_-]eyJ)[A-Za-z0-9_-]{8,}\.(eyJ[A-Za-z0-9_-]{8,})\.[A-Za-z0-9_-]{16,}", _check_jwt),
    ("주소에 든 비밀번호", r"://([^\s/:@'\"<>]{1,64}):([^\s/@'\"<>]{8,128})@([A-Za-z0-9.-]+)", _check_url_cred),
))


def _rule_hits(text: str) -> Iterator[Tuple[int, str]]:
    """글 전체에서 (위치, 규칙 이름). 어느 규칙도 줄을 넘어 맞지 않는다."""
    for name, rx, check in _RULES:
        for m in rx.finditer(text):
            label = check(m, text) if check else name
            if label:
                yield m.start(), label


def format_rules_for_line(line: str) -> List[str]:
    """이 줄에 걸리는 형식 규칙 이름들. 예외 표시가 있으면 빈 목록."""
    if ALLOW_MARKER in line:
        return []
    return list(dict.fromkeys(label for _off, label in _rule_hits(line)))


# ── 3. 로컬 값 ────────────────────────────────────────────────

class LocalSecret(NamedTuple):
    name: str
    source: str                 # 표시용 경로 (값 아님)
    needles: Tuple[str, ...]
    numeric: bool               # True = 숫자 경계까지 맞아야 일치


_SECRET_SEGMENTS = {
    "KEY", "KEYS", "APIKEY", "APPKEY", "TOKEN", "TOKENS", "SECRET", "SECRETS", "APPSECRET",
    "CREDENTIAL", "CREDENTIALS", "BYPASS", "PRIVATE", "SIGNATURE", "SIGNING", "PAT",
}
_PASSWORD_SEGMENTS = {"PASSWORD", "PASSWD", "PWD", "PASS"}
_ACCOUNT_SEGMENTS = {"ACCOUNT", "ACNT", "ACCT", "CANO"}
_WHOLE_URL_SEGMENTS = {"WEBHOOK", "DSN"}
_PUBLIC_PREFIXES = ("NEXT_PUBLIC_", "VITE_", "EXPO_PUBLIC_", "REACT_APP_")
_PUBLIC_SEGMENTS = {"ANON", "PUBLISHABLE"}
# 이름이 비밀값 꼴이 아닐 때, 값이 길고 무작위여도 비밀로 보지 않는 이름 조각
_BENIGN_SEGMENTS = {
    "ID", "IDS", "REF", "URL", "URI", "HOST", "PORT", "REGION", "MODEL", "MODE", "NAME", "EMAIL",
    "PATH", "DIR", "ENV", "VERSION", "DATE", "TZ", "AGENT", "DOMAIN", "ORIGIN", "BUCKET", "TABLE",
    "SCHEMA", "STAT",
}
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_RANDOM_SHAPE_RE = re.compile(r"[A-Za-z0-9+/=_.:%-]+")
_URL_TOKEN_SPLIT_RE = re.compile(r"[\s/?&=:#\"'<>,;()]+")
_DOMAIN_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")


def parse_env_text(text: str) -> List[Tuple[str, str]]:
    """`.env` 꼴 글에서 (이름, 값) 목록. 따옴표·줄 끝 주석을 걷어낸다."""
    out: List[Tuple[str, str]] = []
    for raw in text.splitlines():
        if raw.lstrip().startswith("#"):
            continue
        m = _ENV_LINE_RE.match(raw)
        if not m:
            continue
        name, value = m.group(1), m.group(2).strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out.append((name, value))
    return out


def _char_classes(value: str) -> int:
    return sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))


_PATH_SEGMENTS = {"PATH", "DIR", "FILE", "HOME", "ROOT"}


def _looks_like_path(segs: set, value: str) -> bool:
    """파일 경로 꼴인가. base64 값도 `/` 로 시작할 수 있어 `/` 하나로는 경로로 보지 않는다."""
    if value.startswith(("~/", "./", "../")):
        return True
    if not value.startswith("/"):
        return False
    return bool(segs & _PATH_SEGMENTS) or re.search(r"\.[A-Za-z0-9]{1,5}$", value) is not None \
        or os.path.exists(value)


def classify_env_value(name: str, value: str) -> Optional[Tuple[Tuple[str, ...], bool]]:
    """이 변수를 비밀로 다룰지. 다루면 (찾을 문자열들, 숫자 여부), 아니면 None."""
    up = name.upper()
    segs = set(up.split("_"))
    if not value or up.startswith(_PUBLIC_PREFIXES) or segs & _PUBLIC_SEGMENTS:
        return None
    named_secret = bool(segs & (_SECRET_SEGMENTS | _PASSWORD_SEGMENTS | _WHOLE_URL_SEGMENTS))
    if "://" in value:
        # 주소가 든 값: 주소 전체가 아니라 그 안의 비밀 부분만 찾는다(기본 주소는 코드에도 흔하다).
        found: List[str] = []
        m = _URL_CRED_RE.search(value)
        if m and not _PLACEHOLDER_PW_RE.search(m.group(2)):
            found.append(m.group(2))
        if named_secret:
            for token in _URL_TOKEN_SPLIT_RE.split(value):
                if (len(token) >= 20 and len(set(token)) >= 10 and _char_classes(token) >= 2
                        and not _DOMAIN_RE.fullmatch(token)):
                    found.append(token)
        if segs & _WHOLE_URL_SEGMENTS and len(value) >= 24:
            found.append(value)
        return (tuple(dict.fromkeys(found)), False) if found else None
    if _looks_like_path(segs, value):
        return None
    if segs & _ACCOUNT_SEGMENTS:
        digits = re.sub(r"[-\s]", "", value)
        if digits.isdigit() and len(digits) >= 8:
            needles = [value, digits]
            if len(digits) == 10:                       # KIS: 앞 8자리가 계좌, 뒤 2자리가 상품 코드
                needles.append(digits[:8])
            return tuple(dict.fromkeys(needles)), True
    distinct, classes = len(set(value)), _char_classes(value)
    # 이름이 비밀값 꼴: 12자 이상이면 받고, 8~11자는 낱말(`disabled` 등)이 아닌 것만 받는다.
    is_secret_name = bool(segs & _SECRET_SEGMENTS) and distinct >= 6 and (
        len(value) >= 12 or (len(value) >= 8 and classes >= 2 and not value.isalpha()))
    is_password_name = bool(segs & _PASSWORD_SEGMENTS) and len(value) >= 8 and distinct >= 5
    # 이름은 평범한데 값이 길고 무작위인 것 (이름에 KEY 가 없는 키)
    is_random_shape = (not segs & _BENIGN_SEGMENTS and len(value) >= 16 and distinct >= 10
                       and _RANDOM_SHAPE_RE.fullmatch(value) is not None and classes >= 2)
    if not (is_secret_name or is_password_name or is_random_shape):
        return None
    needles = [value]
    for variant in (quote(value, safe=""), unquote(value)):
        if variant != value and len(variant) >= 12:
            needles.append(variant)
    return tuple(dict.fromkeys(needles)), False


def discover_env_files(roots: Iterable[str]) -> Tuple[List[str], List[str]]:
    """(실제 환경 파일, 예시 환경 파일). 각 root 와 그 바로 아래 폴더까지만 본다."""
    real: List[str] = []
    example: List[str] = []
    seen = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        dirs = [root]
        try:
            for entry in sorted(os.listdir(root)):
                if entry in (".git", "node_modules", ".claude"):
                    continue
                full = os.path.join(root, entry)
                if os.path.isdir(full) and not os.path.islink(full):
                    dirs.append(full)
        except OSError:
            continue
        for d in dirs:
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for base in names:
                full = os.path.join(d, base)
                if not _is_env_name(base) or full in seen or not os.path.isfile(full):
                    continue
                seen.add(full)
                (example if base.lower().endswith(_EXAMPLE_SUFFIXES) else real).append(full)
    return real, example


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


class LocalSources(NamedTuple):
    secrets: List[LocalSecret]
    env_files: List[str]        # 찾은 실제 환경 파일
    unreadable: List[str]       # 그중 읽지 못한 것 (권한·sandbox)


def load_local_secrets(roots: Sequence[str]) -> LocalSources:
    """대조할 로컬 값 목록. 읽지 못한 환경 파일은 숨기지 않고 따로 돌려준다."""
    real, example = discover_env_files(roots)
    placeholders = set()
    for path in example:
        try:
            placeholders.update(v for _n, v in parse_env_text(_read_text(path)) if v)
        except OSError:
            continue
    secrets: List[LocalSecret] = []
    unreadable: List[str] = []
    seen_needles = set()
    for path in real:
        shown = path
        for root in roots:
            if root and path.startswith(root.rstrip("/") + "/"):
                shown = os.path.relpath(path, root)
                break
        try:
            pairs = parse_env_text(_read_text(path))
        except OSError:
            unreadable.append(path)
            continue
        for name, value in pairs:
            if value in placeholders:
                continue
            got = classify_env_value(name, value)
            if got is None:
                continue
            needles = tuple(n for n in got[0] if n not in seen_needles)
            if not needles:
                continue
            seen_needles.update(needles)
            secrets.append(LocalSecret(name, shown, needles, got[1]))
    return LocalSources(secrets, real, unreadable)


@functools.lru_cache(maxsize=None)
def _numeric_rx(needle: str):
    return re.compile(r"(?<![0-9])" + re.escape(needle) + r"(?![0-9])")


def _needle_offsets(needle: str, numeric: bool, text: str) -> Iterator[int]:
    """글에서 값이 나오는 위치들. 숫자 값은 앞뒤가 숫자가 아닐 때만 센다."""
    if numeric:
        for m in _numeric_rx(needle).finditer(text):
            yield m.start()
        return
    pos = text.find(needle)
    while pos >= 0:
        yield pos
        pos = text.find(needle, pos + len(needle))


# ── 추가된 줄 뽑기 ────────────────────────────────────────────

_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def iter_added_lines(stream: Iterable[str]) -> Iterator[Tuple[str, str, int, str]]:
    """unified diff 에서 (커밋, 경로, 줄 번호, 추가된 줄)."""
    commit = ""
    path: Optional[str] = None
    lineno = 0
    in_hunk = False
    for raw in stream:
        line = raw[:-1] if raw.endswith("\n") else raw
        if line.startswith(COMMIT_MARK):
            commit, path, in_hunk = line[len(COMMIT_MARK):].strip(), None, False
            continue
        if line.startswith("diff --git "):
            path, in_hunk = None, False
            continue
        if line.startswith("@@ "):
            m = _HUNK_RE.match(line)
            if m:
                lineno, in_hunk = int(m.group(1)), True
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                target = line[4:]
                path = None if target == "/dev/null" else (target[2:] if target.startswith("b/") else target)
            continue
        if path is None:
            continue
        if line.startswith("+"):
            yield commit, path, lineno, line[1:]
            lineno += 1
        elif line.startswith(" "):
            lineno += 1


def _scan_blob(commit: str, path: str, blob: str, lineno_at: Callable[[int], int],
               secrets: Sequence[LocalSecret], out: List[Finding]) -> None:
    """줄들을 `\n` 으로 이은 글 한 덩어리를 검사한다. lineno_at(i) = i번째 줄(0부터)의 파일 줄 번호.

    줄마다 파이썬 루프를 돌지 않는다 — 규칙·값을 덩어리 전체에 한 번씩 돌리고, 맞은 곳만
    줄 번호로 바꾼다.
    """
    hits: List[Tuple[int, str, bool]] = []      # (위치, 규칙, 예외 표시를 받는가)
    for off, label in _rule_hits(blob):
        hits.append((off, label, True))
    for secret in secrets:
        rule = "로컬 값과 일치: %s (%s)" % (secret.name, secret.source)
        for needle in secret.needles:
            for off in _needle_offsets(needle, secret.numeric, blob):
                hits.append((off, rule, False))
    if not hits:
        return
    hits.sort()
    pos = line = 0
    for off, rule, allowable in hits:
        line += blob.count("\n", pos, off)
        pos = off
        if allowable:
            start = blob.rfind("\n", 0, off) + 1
            end = blob.find("\n", off)
            if blob.find(ALLOW_MARKER, start, len(blob) if end < 0 else end) >= 0:
                continue
        out.append(Finding(path, lineno_at(line), rule, commit))


def scan_added(rows: Iterable[Tuple[str, str, int, str]],
               secrets: Sequence[LocalSecret]) -> Tuple[List[Finding], int, int]:
    """추가된 줄을 검사. (발견, 파일 수, 줄 수)."""
    out: List[Finding] = []
    files = set()
    n_lines = 0
    key: Optional[Tuple[str, str]] = None
    nos: List[int] = []
    texts: List[str] = []

    def flush() -> None:
        if texts and key is not None:
            _scan_blob(key[0], key[1], "\n".join(texts), nos.__getitem__, secrets, out)

    for commit, path, no, text in rows:
        n_lines += 1
        if key != (commit, path) or len(texts) >= CHUNK_LINES:
            flush()
            key, nos, texts = (commit, path), [], []
            files.add(key)
        nos.append(no)
        texts.append(text)
    flush()
    return list(dict.fromkeys(out)), len(files), n_lines


# ── git ───────────────────────────────────────────────────────

_GIT = ["git", "-c", "core.quotePath=false"]


def _git_out(args: Sequence[str]) -> str:
    return subprocess.run(_GIT + list(args), check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE).stdout.decode("utf-8", "replace")


def _git_lines(args: Sequence[str]) -> Iterator[str]:
    """출력을 줄 단위로 흘려 읽는다. 줄 안의 `\\r` 로는 끊지 않는다(diff 구조가 깨진다).

    🚨 오류 출력은 파이프가 아니라 임시 파일로 받는다. 파이프로 받고 표준 출력만 읽으면,
       git 이 경고를 파이프 용량(64KB)보다 많이 쓰는 순간 서로 기다리며 멈춘다
       (2026-12-28 300KB 경고로 정지 재현 — `tests/test_secret_scan.py` 가 지킨다).
    """
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(_GIT + list(args), stdout=subprocess.PIPE, stderr=err)
        assert proc.stdout is not None
        for raw in io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace", newline="\n"):
            yield raw
        if proc.wait() != 0:
            err.seek(0)
            detail = err.read().decode("utf-8", "replace").strip()[-300:]
            raise RuntimeError("git %s 실패: %s" % (" ".join(args[:2]), detail))


def repo_roots() -> List[str]:
    """환경 파일을 찾을 곳: 지금 작업 폴더의 최상위 + (worktree 라면) 원래 저장소 폴더."""
    top = _git_out(["rev-parse", "--show-toplevel"]).strip()
    roots = [top]
    common = _git_out(["rev-parse", "--git-common-dir"]).strip()
    common = os.path.normpath(common if os.path.isabs(common) else os.path.join(os.getcwd(), common))
    if os.path.basename(common) == ".git":
        main = os.path.dirname(common)
        if os.path.realpath(main) != os.path.realpath(top):
            roots.append(main)
    return roots


def scan_staged(secrets: Sequence[LocalSecret]) -> Tuple[List[Finding], int, int]:
    names = [n for n in _git_out(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"]).split("\0") if n]
    findings = [Finding(n, 0, r) for n in names for r in [forbidden_name(n)] if r]
    diff = _git_lines(["diff", "--cached", "--no-color", "--no-ext-diff", "-U0", "--diff-filter=ACMR"])
    found, _n_files, n_lines = scan_added(iter_added_lines(diff), secrets)
    return findings + found, len(names), n_lines


def scan_rev_range(rev_range: str, max_count: Optional[int],
                   secrets: Sequence[LocalSecret]) -> Tuple[List[Finding], int, int, int]:
    limit = ["-n", str(max_count)] if max_count else []
    findings: List[Finding] = []
    commit = ""
    n_commits = 0
    for raw in _git_lines(["log", "--no-color", "--format=" + COMMIT_MARK + "%H", "--name-only",
                           "--diff-filter=ACMR"] + limit + [rev_range]):
        line = raw.rstrip("\n")
        if line.startswith(COMMIT_MARK):
            commit = line[len(COMMIT_MARK):].strip()
            n_commits += 1
        elif line:
            reason = forbidden_name(line)
            if reason:
                findings.append(Finding(line, 0, reason, commit))
    diff = _git_lines(["log", "-p", "--no-color", "--no-ext-diff", "-U0", "--diff-filter=ACMR",
                       "--format=" + COMMIT_MARK + "%H"] + limit + [rev_range])
    found, n_files, n_lines = scan_added(iter_added_lines(diff), secrets)
    return findings + found, n_commits, n_files, n_lines


def scan_tree(secrets: Sequence[LocalSecret]) -> Tuple[List[Finding], int, int, int]:
    """추적 중인 파일 전체. (발견, 글자 파일 수, 건너뛴 이진 파일 수, 줄 수)."""
    top = _git_out(["rev-parse", "--show-toplevel"]).strip()
    names = [n for n in _git_out(["ls-files", "-z"]).split("\0") if n]
    out = [Finding(n, 0, r) for n in names for r in [forbidden_name(n)] if r]
    n_binary = n_lines = 0
    for name in names:
        try:
            with open(os.path.join(top, name), "rb") as f:
                if b"\0" in f.read(8192):
                    n_binary += 1
                    continue
                f.seek(0)
                base = 0                                    # 이 덩어리 앞까지의 줄 수
                while True:
                    block = f.read(TREE_BLOCK_BYTES)
                    if not block:
                        break
                    if len(block) == TREE_BLOCK_BYTES:
                        block += f.readline()               # 줄 중간에서 자르지 않는다
                    text = block.decode("utf-8", "replace")
                    _scan_blob("", name, text, lambda i, b=base: b + i + 1, secrets, out)
                    base += text.count("\n") + (0 if text.endswith("\n") else 1)
                n_lines += base
        except OSError:
            continue
    return list(dict.fromkeys(out)), len(names) - n_binary, n_binary, n_lines


# ── 출력 ──────────────────────────────────────────────────────

def _local_note(src: Optional[LocalSources]) -> str:
    if src is None:
        return "로컬 값 대조 끔"
    if not src.env_files:
        return "로컬 환경 파일 0개 — 값 대조는 건너뜀(이름·형식 검사만)"
    note = "로컬 값 %d개 대조(환경 파일 %d개)" % (len(src.secrets), len(src.env_files))
    if src.unreadable:
        note += " · 🚨 그중 %d개는 읽지 못해 대조에서 빠짐" % len(src.unreadable)
    return note


def report(findings: Sequence[Finding], scope: str, note: str) -> int:
    if not findings:
        print("[비밀값 검사] 통과 — %s · %s" % (scope, note), file=sys.stderr)
        return 0
    print("[비밀값 검사] 중단 — %d건 (%s · %s)" % (len(findings), scope, note), file=sys.stderr)
    for f in findings[:MAX_REPORT]:
        where = f.path if f.line == 0 else "%s:%d" % (f.path, f.line)
        prefix = (f.commit[:10] + " ") if f.commit else ""
        print("  %s%s — %s" % (prefix, where, f.rule), file=sys.stderr)
    if len(findings) > MAX_REPORT:
        print("  … 외 %d건" % (len(findings) - MAX_REPORT), file=sys.stderr)
    print("값은 표시하지 않는다. 그 줄에서 값을 빼고 환경 변수로 읽게 고친 뒤 다시 커밋한다.\n"
          "이미 다른 곳에 올라간 값이면 지우는 것으로 끝나지 않는다 — 발급처에서 교체한다.\n"
          "형식 규칙이 가짜 값(시험·문서)에 걸렸으면 그 줄에 `%s` 를 적는다. "
          "이름·로컬 값 규칙에는 예외가 없다." % ALLOW_MARKER, file=sys.stderr)
    return 1


def list_sources(roots: Sequence[str]) -> int:
    src = load_local_secrets(roots)
    print("찾는 곳: %d곳" % len(roots))
    for root in roots:
        print("  " + root)
    print("실제 환경 파일: %d개 (읽지 못한 것 %d개)" % (len(src.env_files), len(src.unreadable)))
    for path in src.env_files:
        if path in src.unreadable:
            print("  %s — 읽지 못함" % path)
        else:
            print("  %s — 변수 %d개" % (path, len(parse_env_text(_read_text(path)))))
    print("대조 대상 값: %d개 (이름만 표시)" % len(src.secrets))
    for s in src.secrets:
        print("  %s (%s)%s" % (s.name, s.source, " · 숫자" if s.numeric else ""))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="비밀값이 커밋에 들어가는 것을 막는 검사")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="스테이징된 변경 (기본)")
    mode.add_argument("--rev-range", metavar="RANGE", help="커밋 범위의 추가된 줄 (예: origin/main..HEAD)")
    mode.add_argument("--tree", action="store_true", help="추적 중인 파일 전체")
    mode.add_argument("--list-sources", action="store_true", help="대조하는 환경 파일·변수 이름")
    ap.add_argument("--max-count", type=int, help="--rev-range 에서 볼 커밋 수 상한")
    ap.add_argument("--no-local-values", action="store_true", help="로컬 값 대조를 끈다")
    args = ap.parse_args(argv)
    try:
        roots = repo_roots()
        if args.list_sources:
            return list_sources(roots)
        src = None if args.no_local_values else load_local_secrets(roots)
        secrets: Sequence[LocalSecret] = src.secrets if src else []
        note = _local_note(src)
        if args.rev_range:
            findings, n_commits, n_files, n_lines = scan_rev_range(args.rev_range, args.max_count, secrets)
            scope = "커밋 %d개 · 파일 %d개 · 추가 줄 %d줄" % (n_commits, n_files, n_lines)
        elif args.tree:
            findings, n_text, n_binary, n_lines = scan_tree(secrets)
            scope = "글자 파일 %d개 · 이진 파일 %d개 건너뜀 · %d줄" % (n_text, n_binary, n_lines)
        else:
            findings, n_files, n_lines = scan_staged(secrets)
            scope = "파일 %d개 · 추가 줄 %d줄" % (n_files, n_lines)
        return report(findings, scope, note)
    except Exception as exc:  # 검사가 죽으면 통과시키지 않는다
        print("[비밀값 검사] 검사 자체가 실패했다 — 커밋을 중단한다: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
