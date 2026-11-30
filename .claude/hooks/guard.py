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
_REPO_OPT = r"(?:\s+(?:-R\S+|-R(?:=|\s+)\S+|--repo(?:=|\s+)\S+))*"
GH_MERGE = re.compile(r"\bgh" + _REPO_OPT + r"\s+pr" + _REPO_OPT + r"\s+merge\b[^|;&\n]*")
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


def commands_in(cmd, depth=0):
    """명령과, 그 안에서 `bash -c '...'`처럼 셸에 넘긴 명령들. 셸 안의 명령도 같은 규칙으로 본다."""
    out = [cmd]
    if depth > 3:
        return out
    for seg in re.split(r"&&|\|\||[|;&\n]", cmd):
        try:
            toks = shlex.split(seg)
        except ValueError:
            continue
        for n, t in enumerate(toks[:-2]):
            if os.path.basename(t) in SHELLS and re.fullmatch(r"-\w*c\w*", toks[n + 1]):
                out += commands_in(toks[n + 2], depth + 1)
    return out


def merge_is_auto(text):
    """`gh pr merge`의 실제 옵션에 --auto가 있는지. --body "…--auto…" 같은 글 속 문자열은 치지 않는다."""
    try:
        toks = shlex.split(text)
    except ValueError:
        toks = text.split()
    if any(t == "--admin" or t.startswith("--admin=") for t in toks):
        return False
    return any(t in ("--auto", "--auto=true", "--auto=1") for t in toks)


def pushes_main(seg, cwd):
    """명령 한 토막이 git push로 main/master를 바꾸는지. refspec이 없거나 HEAD면 지금 브랜치로 본다."""
    try:
        toks = shlex.split(seg)
    except ValueError:
        toks = seg.split()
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
    for cmd in commands_in(full):
        if SECRET_IN_CMD.search(cmd) and READ_VERBS.search(cmd):
            block("비밀 파일을 읽는 명령입니다.")
        for seg in re.split(r"&&|\|\||[|;&\n]", cmd):
            if pushes_main(seg, cwd):
                block("main에 직접 push할 수 없습니다. 브랜치에 커밋하고 PR을 올리세요.")
        for m in GH_MERGE.finditer(cmd):
            if not merge_is_auto(m.group(0)):
                block("PR을 직접 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")
        if API_MERGE.search(cmd):
            block("API로 PR을 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")
    cmd = full

    top = git(["rev-parse", "--show-toplevel"], cwd)
    if not top:
        return
    rules = repo_rules(top)
    if rules is None:
        block(".claude/guard.toml을 읽지 못했습니다(문법 오류나 틀린 정규식). 고칠 때까지 위험 명령을 가릴 수 없습니다.")
    for pattern, why in rules:
        if re.search(pattern, cmd):
            block("사람 승인이 필요한 명령입니다.\n규칙: %s%s" % (pattern, "\n이유: " + why if why else ""))


if __name__ == "__main__":
    main()
