#!/usr/bin/env python3
"""되돌릴 수 없는 일을 Claude 세션이 혼자 하지 못하게 막는 훅. agent-ops의 bin/sync-repo가 넣는다. 손으로 고치지 않는다.

막는 것
1) main/master에 직접 push(HEAD·refs/heads/main·--all 포함)
2) 비밀 파일 읽기(.env, 키, 토큰 파일, ~/.ssh·~/.aws·gh 인증 파일)
3) 자동 병합이 아닌 PR 병합(`gh -R … pr merge`, `--admin`, `gh api …/merge` 포함. `gh pr merge --auto`는 허용: CI가 통과해야 GitHub가 병합한다)
4) 이 저장소가 .claude/guard.toml에 적은 위험 명령(배포, 발송, 게시, 운영 데이터 변경)

막히면 실행하지 말고 사용자에게 묻는다. 종료 코드 2 = 막음(Claude Code 규칙).
"""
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
    r"|(^|/)\.ssh(/(?![^/]*\.pub$)|$)|(^|/)\.aws(/(credentials|config))?$|(^|/)\.config/gh(/hosts\.yml)?$|(^|/)gh/hosts\.yml$"
    r"|(^|/)\.docker/config\.json$|(^|/)gcloud/")
SECRET_IN_CMD = re.compile("|".join([
    r"(?<![\w.-])(\.env(\.(?!example\b|sample\b|template\b)[\w-]+)?|id_(rsa|ed25519|ecdsa)|[\w./-]*\.pem|\.netrc)(?![\w.-])",
    r"(?<![\w.-])\.ssh(?![\w.-])",
    r"/credentials(?![\w.-])|[\w./-]*credentials[\w.-]*\.json(?![\w.-])",
    r"[\w./-]*[\w-]\.key(?![\w.-])",
    r"\bgh/hosts\.yml(?![\w.-])",
    r"\.git-credentials(?![\w.-])|\.docker/config\.json|\bgcloud/",
]))
READ_VERBS = re.compile(
    r"\b(cat|less|more|head|tail|grep|rg|awk|sed|cp|mv|scp|source|base64|xxd|strings|nl|bat|python3?|node|printenv|env)\b|(^|\s)\.\s")


MAIN = ("main", "master")
GIT_OPT_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
PUSH_OPT_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
# gh의 -R/--repo는 pr 앞에도 올 수 있다(`gh -R o/r pr merge 1`).
GH_MERGE = re.compile(r"\bgh((?:\s+(?:-R|--repo)(?:=|\s+)\S+)*)\s+pr((?:\s+(?:-R|--repo)(?:=|\s+)\S+)*)\s+merge\b[^|;&\n]*")
GH_API_MERGE = re.compile(r"\bgh\s+api\b[^|;&\n]*(pulls/\d+/merge\b|mergePullRequest)")


def block(msg):
    print(msg + "\n실행하지 말고 사용자에게 확인을 받으세요.", file=sys.stderr)
    sys.exit(2)


def git(args, cwd):
    p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    return p.stdout.strip() if p.returncode == 0 else ""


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


def repo_rules(top):
    """.claude/guard.toml의 [[commands]] → [(정규식, 이유)]. 파일이 없으면 빈 목록, 읽지 못하면 None."""
    path = os.path.join(top, ".claude", "guard.toml")
    if not os.path.exists(path):
        return []
    try:
        import tomllib
        with open(path, "rb") as f:
            data = tomllib.load(f)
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
        return
    if tool != "Bash":
        return

    cmd = str(ti.get("command", ""))
    if SECRET_IN_CMD.search(cmd) and READ_VERBS.search(cmd):
        block("비밀 파일을 읽는 명령입니다.")
    for seg in re.split(r"&&|\|\||[|;&\n]", cmd):
        if pushes_main(seg, cwd):
            block("main에 직접 push할 수 없습니다. 브랜치에 커밋하고 PR을 올리세요.")
    for m in GH_MERGE.finditer(cmd):
        if not re.search(r"--auto(=true)?(\s|$)", m.group(0) + " ") or re.search(r"--admin\b|--auto=(?!true\b)", m.group(0)):
            block("PR을 직접 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")
    if GH_API_MERGE.search(cmd):
        block("gh api로 PR을 병합하지 않습니다. `gh pr merge --auto --squash`로 자동 병합만 켜세요.")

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
