"""비밀값 커밋 차단 검사(`scripts/git/secret_scan.py`) 회귀 시험 (2026-12-28).

## 왜

이 저장소는 PUBLIC 인데 커밋 전에 비밀값을 걸러 주는 기계 장치가 0개였다.
검사가 조용히 무뎌지면(규칙이 안 걸리거나, 훅이 본체를 못 찾고 통과시키거나) 있는 줄만 알고
없는 상태가 된다. 그래서 규칙 단위뿐 아니라 **실제 `git commit` 이 멈추는지**까지 본다.

🚨 가짜 값은 전부 조각을 이어 붙여 만든다. 완성된 꼴을 그대로 적으면 이 파일 자체가
   검사에 걸려 커밋되지 않는다(그리고 그래야 맞다).
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts" / "git"))

import secret_scan as S  # noqa: E402

SCRIPT = _ROOT / "scripts" / "git" / "secret_scan.py"
INSTALLER = _ROOT / "scripts" / "git" / "install_hooks.sh"


def _jwt(payload: dict) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return ".".join([enc({"alg": "HS256", "typ": "JWT"}), enc(payload), "s" * 43])


_DASHES = "-" * 5
FAKES = {
    "개인 열쇠 블록": _DASHES + "BEGIN OPENSSH " + "PRIVATE KEY" + _DASHES,
    "Anthropic API 키": "sk-" + "ant-" + "api03-" + "a1B2" * 8,
    "OpenAI 계열 API 키": "sk-" + "proj-" + "a1B2c3D4" * 5,
    "Perplexity API 키": "pplx-" + "a1b2c3d4" * 5,
    "Google API 키": "AI" + "za" + "Sy" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q",
    "GitHub 토큰": "gh" + "p_" + "a1B2c3D4e5F6" * 3,
    "AWS 액세스 키": "AK" + "IA" + "Q1W2E3R4T5Y6U7I8",
    "텔레그램 봇 토큰": "123456789" + ":" + "AAa1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q",
    "Supabase 비밀 키": "sb_" + "secret_" + "a1B2c3D4e5F6g7H8i9J0",
    "JWT (service_role)": _jwt({"role": "service_role", "iss": "supabase"}),
    "JWT": _jwt({"sub": "user-1", "exp": 1900000000}),
    "주소에 든 비밀번호": "postgres://" + "admin:" + "Zx9qLm27Rt" + "@db.prod-cluster.internal:5432/app",
}


@pytest.mark.parametrize("rule", sorted(FAKES))
def test_format_rule_catches_fake_value(rule):
    assert rule in S.format_rules_for_line('VALUE = "%s"' % FAKES[rule])


@pytest.mark.parametrize("line", [
    "plain text with nothing special",
    "commit 4ff088cab8deb06495346138ed0a6545acc90933",
    "id = 3f2b8c1e-9a4d-4e7b-b1c2-0d9e8f7a6b5c",
    "class='mask-ant-design-wrapper-with-a-very-long-name-here'",     # sk-ant- 가 낱말 안에 있다
    "task-" + "a1B2c3D4" * 5,
    "anon = '%s'" % _jwt({"role": "anon", "iss": "supabase"}),          # 공개용 키
    "demo = '%s'" % _jwt({"role": "service_role", "iss": "supabase-demo"}),
    "DATABASE_URL=postgres://user:password@localhost:5432/db",          # 자리 표시 값
    "url = f'https://{user}:{password_value}@api.example.com'",
    "XAKIAQ1W2E3R4T5Y6U7I8X",                                           # 긴 대문자열의 일부
    "1234567:short",
])
def test_format_rules_leave_ordinary_text_alone(line):
    assert S.format_rules_for_line(line) == []


def test_allow_marker_exempts_format_rule_on_that_line_only():
    fake = FAKES["GitHub 토큰"]
    assert S.format_rules_for_line("token = '%s'  # %s" % (fake, S.ALLOW_MARKER)) == []
    assert S.format_rules_for_line("token = '%s'" % fake) == ["GitHub 토큰"]


@pytest.mark.parametrize("path,blocked", [
    (".env", True), ("vercel-api/.env.local", True), (".env.production", True),
    ("operator-web/.env.development.local", True),
    (".env.example", False), ("vercel-api/.env.local.example", False), (".env.sample", False),
    ("keys/id_ed25519", True), ("keys/id_ed25519.pub", False), ("certs/store.p12", True),
    (".codex/config.toml", True), (".codex/hooks.json", False), ("api/environment.py", False),
])
def test_forbidden_name(path, blocked):
    assert (S.forbidden_name(path) is not None) is blocked


def test_iter_added_lines_tracks_paths_and_line_numbers():
    diff = "\n".join([
        "diff --git a/a.txt b/a.txt", "index 111..222 100644", "--- a/a.txt", "+++ b/a.txt",
        "@@ -2,0 +3,2 @@ context", "+first", "+++ looks like a header but is content",
        "@@ -10 +12 @@", "-old", "+carriage\rreturn stays in one line",
        "diff --git a/old.txt b/dir/new name.txt", "similarity index 90%",
        "--- a/old.txt", "+++ b/dir/new name.txt", "@@ -1 +1 @@", "-x", "+y",
        "diff --git a/gone.txt b/gone.txt", "--- a/gone.txt", "+++ /dev/null", "@@ -1 +0,0 @@", "-bye",
    ])
    # `\n` 으로만 끊는다 — 검사 본체도 줄 안의 `\r` 로는 끊지 않는다(diff 구조가 깨진다).
    got = [(p, n, t) for _c, p, n, t in S.iter_added_lines(row + "\n" for row in diff.split("\n"))]
    assert got == [
        ("a.txt", 3, "first"),
        ("a.txt", 4, "++ looks like a header but is content"),
        ("a.txt", 12, "carriage\rreturn stays in one line"),
        ("dir/new name.txt", 1, "y"),
    ]


_HEX40 = "0a1b2c3d4e" * 4
_DB_URL = "postgres://" + "admin:" + "Zx9qLm27Rt" + "@db.internal:5432/app"


@pytest.mark.parametrize("name,value,included", [
    ("DART_API_KEY", _HEX40, True),
    ("NAVER_CLIENT_SECRET", "aB3dE6gH9k", True),               # 10자 — 짧아도 무작위면 받는다
    ("FEATURE_TOKEN", "disabled", False),                      # 낱말은 받지 않는다
    ("KIS_SHARED_TOKEN", "1", False),
    ("DB_PASSWORD", "hunter2go", True),
    ("DATA_NASDAQ", "aB3dE6gH9kLmN2pQ5rSt", True),              # 이름에 KEY 가 없는 키
    ("VERCEL_PROJECT_ID", "prj_aB3dE6gH9kLmN2pQ5rSt", False),   # 식별자
    ("NEXT_PUBLIC_API_KEY", _HEX40, False),
    ("SUPABASE_ANON_KEY", _HEX40, False),
    ("SUPABASE_URL", "https://abcdefghijklmnopqrst.supabase.co", False),
    ("GOOGLE_APPLICATION_CREDENTIALS", "/Users/someone/keys/service.json", False),
    ("PUBLIC_DATA_API_KEY", "/Ab3+dE6/gH9kLmN2pQ5rSt==", True),  # `/` 로 시작해도 경로가 아니다
    ("DATABASE_URL", _DB_URL, True),
    ("DATABASE_URL", "postgres://user:password@localhost:5432/app", False),
])
def test_classify_env_value(name, value, included):
    assert (S.classify_env_value(name, value) is not None) is included


def test_classify_env_value_details():
    needles, numeric = S.classify_env_value("KIS_ACCOUNT_NO", "1234567801")
    assert numeric and "12345678" in needles and "1234567801" in needles
    needles, numeric = S.classify_env_value("DATABASE_URL", _DB_URL)
    assert needles == ("Zx9qLm27Rt",) and not numeric          # 주소 전체가 아니라 비밀번호만
    needles, _ = S.classify_env_value("PUBLIC_DATA_API_KEY", "/Ab3+dE6/gH9kLmN2pQ5rSt==")
    assert "%2FAb3%2BdE6%2FgH9kLmN2pQ5rSt%3D%3D" in needles     # 주소에 실린 꼴도 찾는다


def test_load_local_secrets_skips_placeholders_and_duplicates(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / ".env.example").write_text("DART_API_KEY=your_dart_api_key_here\n")
    (tmp_path / ".env").write_text(
        "# comment\nDART_API_KEY=your_dart_api_key_here\nexport FRED_API_KEY='%s'\nFLAG=true\n" % _HEX40)
    (tmp_path / "sub" / ".env.local").write_text("FRED_KEY_COPY=%s\nKOSIS_API_KEY=zY8xW7vU6tS5rQ4p # note\n" % _HEX40)
    secrets, env_files, unreadable = S.load_local_secrets([str(tmp_path)])
    assert sorted(os.path.relpath(p, str(tmp_path)) for p in env_files) == [".env", "sub/.env.local"]
    assert unreadable == []
    assert [(s.name, s.source) for s in secrets] == [("FRED_API_KEY", ".env"), ("KOSIS_API_KEY", "sub/.env.local")]
    assert secrets[1].needles == ("zY8xW7vU6tS5rQ4p",)


# ── 실제 git 저장소에서 ───────────────────────────────────────

pytestmark_git = pytest.mark.skipif(shutil.which("git") is None, reason="git 없음")


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # 🚨 개발자의 전역 git 설정(core.hooksPath 등)이 시험에 새지 않게 한다 — 설치 시험이
    #    전역 훅 폴더에 쓰는 사고를 막는다.
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.test")
    return env


def _run(repo, *cmd, **extra_env):
    env = _env()
    env.update(extra_env)
    return subprocess.run(list(cmd), cwd=str(repo), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True)


def _scan(repo, *args):
    return _run(repo, sys.executable, str(SCRIPT), *args)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    assert _run(root, "git", "init", "-q").returncode == 0
    (root / "README.md").write_text("hello\n")
    _run(root, "git", "add", "README.md")
    assert _run(root, "git", "commit", "-q", "-m", "init").returncode == 0
    return root


@pytestmark_git
def test_staged_clean_change_passes_and_says_what_it_checked(repo):
    (repo / "a.py").write_text("x = 1\n")
    _run(repo, "git", "add", "a.py")
    res = _scan(repo)
    assert res.returncode == 0
    assert "통과" in res.stderr and "로컬 환경 파일 0개" in res.stderr    # 건너뛴 검사를 숨기지 않는다


@pytestmark_git
def test_staged_format_secret_blocks_without_echoing_the_value(repo):
    fake = FAKES["Anthropic API 키"]
    (repo / "conf.py").write_text("a = 1\nb = 2\nKEY = '%s'\n" % fake)
    _run(repo, "git", "add", "conf.py")
    res = _scan(repo)
    assert res.returncode == 1
    assert "conf.py:3" in res.stderr and "Anthropic API 키" in res.stderr
    assert fake not in res.stdout + res.stderr and fake[:12] not in res.stdout + res.stderr


@pytestmark_git
def test_staged_local_env_value_blocks_by_variable_name(repo):
    raw = "/Ab3+dE6/gH9kLmN2pQ5rSt=="
    (repo / ".env").write_text("PUBLIC_DATA_API_KEY=%s\nKIS_ACCOUNT_NO=1234567801\n" % raw)   # 스테이징하지 않는다
    (repo / "notes.md").write_text("call ?serviceKey=%s\n" % "%2FAb3%2BdE6%2FgH9kLmN2pQ5rSt%3D%3D")
    (repo / "order.json").write_text('{"CANO": "12345678", "other": 9123456780155}\n')
    _run(repo, "git", "add", "notes.md", "order.json")
    res = _scan(repo)
    assert res.returncode == 1
    assert "notes.md:1 — 로컬 값과 일치: PUBLIC_DATA_API_KEY (.env)" in res.stderr
    assert "order.json:1 — 로컬 값과 일치: KIS_ACCOUNT_NO (.env)" in res.stderr
    assert raw not in res.stderr and "12345678" not in res.stderr
    # 다른 숫자열에 묻힌 같은 숫자는 계좌로 보지 않는다
    (repo / "order.json").write_text('{"other": 9123456780155}\n')
    (repo / "notes.md").write_text("nothing\n")
    _run(repo, "git", "add", "notes.md", "order.json")
    assert _scan(repo).returncode == 0
    # 값 대조를 끄면 같은 변경이 통과한다 = 위 차단은 값 대조가 낸 것이다
    (repo / "order.json").write_text('{"CANO": "12345678"}\n')
    _run(repo, "git", "add", "order.json")
    assert _scan(repo).returncode == 1 and _scan(repo, "--no-local-values").returncode == 0


@pytestmark_git
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="권한 시험은 일반 사용자에서만 의미가 있다")
def test_unreadable_env_file_is_reported_not_silently_skipped(repo):
    """sandbox·권한 때문에 환경 파일을 못 읽으면 값 대조가 조용히 빈다. 통과 문구에 드러나야 한다."""
    env_file = repo / ".env"
    env_file.write_text("FRED_API_KEY=%s\n" % _HEX40)
    env_file.chmod(0)
    try:
        (repo / "a.py").write_text("x = 1\n")
        _run(repo, "git", "add", "a.py")
        res = _scan(repo)
    finally:
        env_file.chmod(0o600)
    assert res.returncode == 0 and "1개는 읽지 못해 대조에서 빠짐" in res.stderr


@pytestmark_git
def test_force_added_env_file_blocks_and_example_file_passes(repo):
    (repo / ".env.example").write_text("DART_API_KEY=your_key_here\n")
    _run(repo, "git", "add", ".env.example")
    assert _scan(repo).returncode == 0
    (repo / ".env").write_text("FLAG=true\n")
    _run(repo, "git", "add", "-f", ".env")
    res = _scan(repo)
    assert res.returncode == 1 and ".env — 환경 파일" in res.stderr


@pytestmark_git
def test_rev_range_and_tree_find_already_committed_secret(repo):
    fake = FAKES["텔레그램 봇 토큰"]
    (repo / "bot.py").write_text("TOKEN = '%s'\n" % fake)
    _run(repo, "git", "add", "bot.py")
    assert _run(repo, "git", "commit", "-q", "-m", "oops").returncode == 0
    sha = _run(repo, "git", "rev-parse", "HEAD").stdout.strip()
    res = _scan(repo, "--rev-range", "HEAD")
    assert res.returncode == 1 and "%s bot.py:1 — 텔레그램 봇 토큰" % sha[:10] in res.stderr
    assert "커밋 2개" in res.stderr
    res = _scan(repo, "--tree")
    assert res.returncode == 1 and "bot.py:1" in res.stderr
    assert _scan(repo, "--rev-range", "HEAD~1").returncode == 0


def test_git_reader_survives_large_stderr_output():
    """git 이 경고를 파이프 용량(64KB)보다 많이 써도 멈추지 않는다.

    오류 출력을 파이프로 받고 표준 출력만 읽으면 서로 기다리며 멈춘다. 되돌리면 이 시험은
    실패가 아니라 **정지**하므로, 별도 프로세스에서 제한 시간을 두고 돌린다.
    """
    noisy = "import sys; sys.stderr.write('w' * 300000); sys.stderr.flush(); print('one'); print('two')"
    code = ("import sys; sys.path.insert(0, %r); import secret_scan as S; S._GIT = [sys.executable, '-c', %r]; "
            "print(list(S._git_lines([])))" % (str(SCRIPT.parent), noisy))
    res = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         universal_newlines=True, timeout=60)
    assert res.returncode == 0 and "['one\\n', 'two\\n']" in res.stdout, res.stderr[-300:]


def test_scan_failure_is_not_a_pass(tmp_path):
    res = _scan(tmp_path)          # git 저장소가 아니다
    assert res.returncode == 2 and "검사 자체가 실패" in res.stderr


@pytest.fixture
def hooked(repo):
    """검사 본체·설치 스크립트를 넣고 훅을 설치한 저장소."""
    dest = repo / "scripts" / "git"
    dest.mkdir(parents=True)
    shutil.copy(str(SCRIPT), str(dest / "secret_scan.py"))
    shutil.copy(str(INSTALLER), str(dest / "install_hooks.sh"))
    hooks = _run(repo, "git", "rev-parse", "--git-path", "hooks").stdout.strip()
    assert hooks == ".git/hooks", "훅 폴더가 시험 저장소 안이 아니다: %s" % hooks
    res = _run(repo, "bash", "scripts/git/install_hooks.sh")
    assert res.returncode == 0, res.stdout + res.stderr
    return repo


def _head(repo):
    return _run(repo, "git", "rev-parse", "HEAD").stdout.strip()


@pytestmark_git
def test_installed_hook_stops_real_commit_and_lets_clean_commit_through(hooked):
    before = _head(hooked)
    (hooked / "leak.py").write_text("K = '%s'\n" % FAKES["GitHub 토큰"])
    _run(hooked, "git", "add", "leak.py")
    res = _run(hooked, "git", "commit", "-q", "-m", "leak")
    assert res.returncode != 0 and "중단" in res.stderr and _head(hooked) == before
    (hooked / "leak.py").write_text("K = os.environ['GH_TOKEN']\n")
    _run(hooked, "git", "add", "leak.py")
    assert _run(hooked, "git", "commit", "-q", "-m", "fixed").returncode == 0 and _head(hooked) != before


@pytestmark_git
def test_hook_falls_back_to_installed_copy_when_branch_lacks_the_script(hooked):
    """오래된 브랜치·worktree 에 본체가 없어도 조용히 통과시키지 않는다."""
    os.remove(str(hooked / "scripts" / "git" / "secret_scan.py"))
    before = _head(hooked)
    (hooked / "leak.py").write_text("K = '%s'\n" % FAKES["AWS 액세스 키"])
    _run(hooked, "git", "add", "leak.py")
    assert _run(hooked, "git", "commit", "-q", "-m", "leak").returncode != 0 and _head(hooked) == before


@pytestmark_git
def test_hook_sees_commit_made_through_a_private_index(hooked):
    """`scripts/git/commit_mine.sh` 는 `GIT_INDEX_FILE` 로 세션 전용 인덱스에서 커밋한다.
    훅이 공유 인덱스만 보면 그 경로의 커밋은 검사 없이 지나간다."""
    idx = str(hooked / "private.idx")
    assert _run(hooked, "git", "read-tree", "HEAD", GIT_INDEX_FILE=idx).returncode == 0
    (hooked / "leak.py").write_text("K = '%s'\n" % FAKES["Perplexity API 키"])
    assert _run(hooked, "git", "add", "leak.py", GIT_INDEX_FILE=idx).returncode == 0
    assert _run(hooked, "git", "diff", "--cached", "--name-only").stdout == ""      # 공유 인덱스는 비어 있다
    before = _head(hooked)
    res = _run(hooked, "git", "commit", "-q", "-m", "leak", GIT_INDEX_FILE=idx)
    assert res.returncode != 0 and "leak.py:1" in res.stderr and _head(hooked) == before


@pytestmark_git
def test_worktree_commit_is_checked_against_env_files_of_the_main_checkout(hooked):
    """세션은 worktree 에서 일하는데 환경 파일은 원래 폴더에만 있다(gitignore 대상이라 worktree 에 안 온다).
    worktree 만 보면 값 대조가 통째로 빈다."""
    (hooked / ".env").write_text("FRED_API_KEY=%s\n" % _HEX40)
    wt = hooked.parent / "wt"
    assert _run(hooked, "git", "worktree", "add", "-q", str(wt), "-b", "side").returncode == 0
    assert not (wt / ".env").exists() and not (wt / "scripts").exists()      # 본체도 환경 파일도 없다
    (wt / "notes.md").write_text("key is %s\n" % _HEX40)
    _run(wt, "git", "add", "notes.md")
    res = _scan(wt)
    assert res.returncode == 1 and "notes.md:1 — 로컬 값과 일치: FRED_API_KEY (.env)" in res.stderr
    before = _head(wt)
    res = _run(wt, "git", "commit", "-q", "-m", "leak")                       # 훅 폴더는 worktree 가 함께 쓴다
    assert res.returncode != 0 and "FRED_API_KEY" in res.stderr and _head(wt) == before


@pytestmark_git
def test_installer_check_detects_drift_and_refuses_foreign_hook(hooked):
    assert _run(hooked, "bash", "scripts/git/install_hooks.sh", "--check").returncode == 0
    with open(str(hooked / "scripts" / "git" / "secret_scan.py"), "a") as f:
        f.write("# changed\n")
    res = _run(hooked, "bash", "scripts/git/install_hooks.sh", "--check")
    assert res.returncode == 1 and "다르다" in res.stdout
    hook = hooked / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho someone-elses-hook\n")
    res = _run(hooked, "bash", "scripts/git/install_hooks.sh")
    assert res.returncode == 1 and hook.read_text() == "#!/bin/sh\necho someone-elses-hook\n"
