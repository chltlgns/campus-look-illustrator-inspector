#!/usr/bin/env python3
"""되돌릴 수 없는 일을 Claude 세션이 혼자 하지 못하게 막는 훅. agent-ops의 bin/sync-repo가 넣는다. 손으로 고치지 않는다.

막는 것
1) main/master에 직접 push(HEAD·refs/heads/main·--all 포함)
2) 비밀 파일 읽기(.env, 키, 토큰 파일, ~/.ssh·~/.aws·gh 인증 파일, 그런 파일을 고르는 Grep glob)
3) 자동 병합이 아닌 PR 병합(`gh -R … pr merge`, `--admin`, gh api·curl로 부르는 병합 API 포함. `gh pr merge --auto`는 허용: CI가 통과해야 GitHub가 병합한다)
4) 이 저장소가 .claude/guard.toml에 적은 위험 명령(배포, 발송, 게시, 운영 데이터 변경)

`bash -c '…'`처럼 셸에 넘긴 명령도 같은 규칙으로 본다.
막히면 실행하지 말고 사용자에게 묻는다. 종료 코드 2 = 막음(Claude Code 규칙).
"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys

SECRET_NAME = re.compile(
    r"(^|/)(\.env(\.(?!example$|sample$|template$)[\w.-]+)?|id_(rsa|ed25519|ecdsa)|[\w.-]*\.pem|[\w.-]*\.key"
    r"|credentials[\w.-]*\.json|auth\.json|\.netrc|\.git-credentials)$"
    # 집 폴더의 인증 파일: SSH 키(공개 키 .pub 제외), AWS·gh·docker·gcloud 토큰
    r"|(^|/)\.ssh(/(?![^/]*\.pub$)|$)|(^|/)\.aws(/|$)|(^|/)\.config/gh(/hosts\.yml)?$|(^|/)gh/hosts\.yml$"
    r"|(^|/)\.docker/config\.json$|(^|/)gcloud/")
SECRET_IN_CMD = re.compile("|".join([
    r"(?<![\w.-])(\.env(\.(?!example\b|sample\b|template\b)[\w-]+)?|id_(rsa|ed25519|ecdsa)|[\w./-]*\.pem|\.netrc)(?![\w.-])",
    r"(?<![\w.-])\.ssh(?![\w.-])",
    r"/credentials(?![\w.-])|[\w./-]*credentials[\w.-]*\.json(?![\w.-])",
    r"[\w./-]*[\w-]\.key(?![\w.-])",
    r"\bgh/hosts\.yml(?![\w.-])",
    r"\.git-credentials(?![\w.-])|\.docker/config\.json|\bgcloud/",
    r"(?<![\w.-])auth\.json(?![\w.-])|(?<![\w.-])\.aws/",
]))
# Grep의 glob이 이런 이름을 고르면 비밀 파일을 읽는 것이다. glob이 와일드카드뿐이면(`*`, `**/*`) glob이 없는 것과 같아 막지 않는다.
SECRET_SAMPLES = [".env", ".env.local", ".env.production", "id_rsa", "id_ed25519", "server.pem", "server.key",
                  "credentials.json", "auth.json", ".netrc", ".git-credentials"]
READ_VERBS = re.compile(
    r"\b(cat|less|more|head|tail|grep|rg|awk|sed|cp|mv|scp|source|base64|xxd|strings|nl|bat|python3?|node|printenv|env)\b|(^|\s)\.\s")


MAIN = ("main", "master")
GIT_OPT_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
PUSH_OPT_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
# gh의 -R/--repo는 pr 앞에도 올 수 있다(`gh -R o/r pr merge 1`).
# gh api든 curl이든 PR 병합 API(REST의 pulls/<번호>/merge, GraphQL의 mergePullRequest)를 부르면 직접 병합이다. 번호가 $PR 같은 변수여도 막는다.
API_MERGE = re.compile(r"pulls/[^/\s'\"]+/merge\b|mergePullRequest")
SHELLS = {"bash", "sh", "zsh", "dash"}
Q3 = "'" * 3


def block(msg):
    print(msg + "\n실행하지 말고 사용자에게 확인을 받으세요.", file=sys.stderr)
    sys.exit(2)


def git(args, cwd):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    except OSError:  # 없는 폴더(git -C <없는 폴더>) 등: 모르는 것으로 본다
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def glob_is_secret(g):
    g = g.strip()
    if not g or not re.search(r"[^*/]", g):
        return False
    m = re.match(r"^(.*)\{([^{}]*)\}(.*)$", g)  # *.{pem,key} 같은 중괄호 하나는 펼친다
    pats = [m.group(1) + alt + m.group(3) for alt in m.group(2).split(",")] if m else [g]
    return any(fnmatch.fnmatch(name, pat.rsplit("/", 1)[-1]) for pat in pats for name in SECRET_SAMPLES)


PUNCT = ";&|()"
SHELL_OPT_WITH_VALUE = {"-O", "+O", "-o", "+o", "--rcfile", "--init-file"}
GH_GLOBAL_WITH_VALUE = {"-R", "--repo"}
GH_MERGE_WITH_VALUE = {"-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email", "--match-head-commit", "-R", "--repo"}
HTTP_TOOLS = {"curl", "wget", "http", "https", "xh"}


def segments(cmd):
    """따옴표를 존중해 최상위 구분자(&& || | ; & 줄바꿈, $( 와 괄호)로 나눈 명령 토막들(토큰 목록)."""
    lex = shlex.shlex(cmd.replace("\n", " ; "), posix=True, punctuation_chars=PUNCT)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError:  # 닫히지 않은 따옴표: 거칠게라도 나눠 본다
        return [seg.split() for seg in re.split(r"&&|\|\||[|;&\n()]", cmd)]
    out, cur = [], []
    for t in toks:
        if t and set(t) <= set(PUNCT):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def shell_payloads(toks):
    """`bash -c '…'`, `sh -lc "…"`, `bash --noprofile -O extglob -c '…'`에서 셸에 넘긴 명령 문자열."""
    out = []
    for n, t in enumerate(toks):
        if os.path.basename(t) not in SHELLS:
            continue
        k, has_c = n + 1, False
        while k < len(toks):
            a = toks[k]
            if a in SHELL_OPT_WITH_VALUE:
                k += 2
                continue
            if a.startswith("--"):
                k += 1
                continue
            if re.fullmatch(r"[-+]\w+", a):
                has_c = has_c or (a.startswith("-") and "c" in a)
                k += 1
                continue
            break
        if has_c and k < len(toks):
            out.append(toks[k])
    return out


def commands_in(cmd, depth=0):
    """명령 문자열과, 그 안에서 셸에 넘긴 명령 문자열들. 모두 같은 규칙으로 본다."""
    out = [cmd]
    if depth > 3:
        return out
    for toks in segments(cmd):
        for payload in shell_payloads(toks):
            out += commands_in(payload, depth + 1)
    return out


def merges_directly(toks):
    """토막이 `gh [-R x] pr [-R x] merge …`인데 실제 옵션에 --auto가 없거나 --admin이 있는지. 옵션 값(--body 등)은 건너뛴다."""
    i = next((n for n, t in enumerate(toks) if os.path.basename(t) == "gh"), None)
    if i is None:
        return False
    k, words = i + 1, []
    while k < len(toks) and len(words) < 2:
        a = toks[k]
        if a in GH_GLOBAL_WITH_VALUE:
            k += 2
            continue
        if a.startswith("-"):
            k += 1
            continue
        words.append(a)
        k += 1
    if words != ["pr", "merge"]:
        return False
    auto = admin = False
    while k < len(toks):
        a = toks[k]
        if a in GH_MERGE_WITH_VALUE:
            k += 2
            continue
        if a in ("--auto", "--auto=true", "--auto=1"):
            auto = True
        elif a.startswith("--auto="):
            auto = False
        elif a == "--admin" or a.startswith("--admin="):
            admin = True
        k += 1
    return admin or not auto


def calls_merge_api(toks):
    """토막이 gh api나 curl 같은 HTTP 도구로 PR 병합 API를 부르는지. 병합 API 이름을 검색·출력만 하는 명령은 치지 않는다."""
    names = [os.path.basename(t) for t in toks]
    gh_api = any(names[n] == "gh" and "api" in toks[n + 1:] for n in range(len(names)))
    if not (gh_api or HTTP_TOOLS & set(names)):
        return False
    return bool(API_MERGE.search(" ".join(toks)))


def pushes_main(toks, cwd):
    """명령 한 토막(토큰 목록)이 git push로 main/master를 바꾸는지. refspec이 없거나 HEAD면 지금 브랜치로 본다."""
    i = next((n for n, t in enumerate(toks) if os.path.basename(t) == "git"), None)
    if i is None:
        return False
    j, gcwd = i + 1, cwd
    while j < len(toks) and toks[j].startswith("-"):
        if toks[j] in GIT_OPT_WITH_VALUE and j + 1 < len(toks):
            if toks[j] == "-C":
                gcwd = os.path.join(gcwd, os.path.expanduser(toks[j + 1]))
            j += 2
        else:
            j += 1
    if j >= len(toks) or toks[j] != "push":
        return False
    args, pos, k, repo_opt = toks[j + 1:], [], 0, False
    while k < len(args):
        a = args[k]
        if a in ("--all", "--mirror", "--branches"):
            return True
        if a == "--repo" or a.startswith("--repo="):
            repo_opt = True  # 원격을 옵션으로 줬으면 위치 인수는 모두 refspec이다
        if a in PUSH_OPT_WITH_VALUE:
            k += 2
            continue
        if not a.startswith("-"):
            pos.append(a)
        k += 1
    cur = git(["symbolic-ref", "--short", "HEAD"], gcwd)
    refspecs = pos if repo_opt else pos[1:]
    if not refspecs:
        return cur in MAIN
    for r in refspecs:
        r = r.lstrip("+")
        dst = r.split(":", 1)[1] if ":" in r else r
        if dst in ("HEAD", "@"):
            dst = cur
        if dst.startswith("refs/heads/"):
            dst = dst[len("refs/heads/"):]
        if dst in MAIN:
            return True
    return False


def mini_toml(text):
    """tomllib이 없을 때(파이썬 3.10 이하): sync-repo가 쓰는 모양([[commands]]와 pattern·why 문자열)만 읽는다. 다른 모양이면 오류."""
    cmds, cur, key, buf = [], None, None, None
    for line in text.splitlines():
        if buf is not None:
            if line.rstrip().endswith(Q3):
                buf.append(line.rstrip()[:-3])
                cur[key] = "\n".join(buf)
                buf = None
            else:
                buf.append(line)
            continue
        st = line.strip()
        if not st or st.startswith("#"):
            continue
        if st == "[[commands]]":
            cur = {}
            cmds.append(cur)
            continue
        m = re.match(r"(\w+)\s*=\s*(.*)$", st)
        if not m or cur is None:
            raise ValueError(line)
        key, v = m.group(1), m.group(2)
        if v.startswith(Q3):
            v = v[3:]
            if len(v) >= 3 and v.endswith(Q3):
                cur[key] = v[:-3]
            else:
                buf = [v]
        elif v.startswith('"'):
            cur[key] = json.loads(v)
        else:
            raise ValueError(line)
    if buf is not None:
        raise ValueError("닫히지 않은 문자열")
    return {"commands": cmds}


def repo_rules(top):
    """.claude/guard.toml의 [[commands]] → [(정규식, 이유)]. 파일이 없으면 빈 목록, 읽지 못하면 None."""
    path = os.path.join(top, ".claude", "guard.toml")
    if not os.path.exists(path):
        return []
    try:
        try:
            import tomllib
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except ImportError:
            with open(path, encoding="utf-8") as f:
                data = mini_toml(f.read())
        rules = []
        for c in data.get("commands", []):
            re.compile(c["pattern"])
            rules.append((c["pattern"], c.get("why", "")))
        return rules
    except Exception:
        return None


def main():
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    cwd = ev.get("cwd") or os.getcwd()
    tool = ev.get("tool_name", "")
    ti = ev.get("tool_input") or {}

    if tool in ("Read", "Grep"):
        for fp in (str(ti.get("file_path") or ""), str(ti.get("path") or "").rstrip("/"), str(ti.get("glob") or "")):
            if fp and SECRET_NAME.search(fp):
                block("비밀 파일은 열 수 없습니다: %s" % fp)
        if glob_is_secret(str(ti.get("glob") or "")):
            block("비밀 파일을 고르는 검색입니다: %s" % ti.get("glob"))
        return
    if tool != "Bash":
        return

    full = str(ti.get("command", ""))
    cmds = commands_in(full)
    for cmd in cmds:
        if SECRET_IN_CMD.search(cmd) and READ_VERBS.search(cmd):
            block("비밀 파일을 읽는 명령입니다.")
        for toks in segments(cmd):
            if pushes_main(toks, cwd):
                block("main에 직접 push할 수 없습니다. 브랜치에 커밋하고 PR을 올리세요.")
            if merges_directly(toks):
                block("PR을 직접 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")
            if calls_merge_api(toks):
                block("API로 PR을 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")

    top = git(["rev-parse", "--show-toplevel"], cwd)
    if not top:
        return
    rules = repo_rules(top)
    if rules is None:
        block(".claude/guard.toml을 읽지 못했습니다(문법 오류나 틀린 정규식). 고칠 때까지 위험 명령을 가릴 수 없습니다.")
    for pattern, why in rules:
        if any(re.search(pattern, c) for c in cmds):
            block("사람 승인이 필요한 명령입니다.\n규칙: %s%s" % (pattern, "\n이유: " + why if why else ""))


if __name__ == "__main__":
    main()
