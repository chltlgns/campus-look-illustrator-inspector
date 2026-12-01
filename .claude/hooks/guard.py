#!/usr/bin/env python3
"""되돌릴 수 없는 일을 Claude 세션이 혼자 하지 못하게 막는 훅. agent-ops의 bin/sync-repo가 넣는다. 손으로 고치지 않는다.

막는 것
1) 비밀 파일 읽기(.env, 키, 토큰 파일, ~/.ssh·~/.aws·gh 인증 파일, 그런 파일을 고르는 Grep glob)
2) 이 저장소가 .claude/guard.toml에 적은 위험 명령(배포, 발송, 게시, 운영 데이터 변경). 명령 전체 글에서 찾는다

main 직접 push와 검사 전 병합은 막지 않는다. GitHub의 main 규칙(PR 필수, check 통과, 우회할 수 있는 사람 없음)이 서버에서 막는다.
이 훅은 동결한다: 우회 방법을 찾아 막는 보강을 하지 않는다. 고치는 때는 맞는 명령을 막을 때와 실제로 사고가 났을 때뿐이다.
막히면 실행하지 말고 사용자에게 묻는다. 종료 코드 2 = 막음(Claude Code 규칙).
"""
import fnmatch
import json
import os
import re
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
Q3 = "'" * 3


def block(msg):
    print(msg + "\n실행하지 말고 사용자에게 확인을 받으세요.", file=sys.stderr)
    sys.exit(2)


def git(args, cwd):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    except OSError:  # 없는 폴더 등: 모르는 것으로 본다
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def glob_is_secret(g):
    g = g.strip()
    if not g or not re.search(r"[^*/]", g):
        return False
    m = re.match(r"^(.*)\{([^{}]*)\}(.*)$", g)  # *.{pem,key} 같은 중괄호 하나는 펼친다
    pats = [m.group(1) + alt + m.group(3) for alt in m.group(2).split(",")] if m else [g]
    return any(fnmatch.fnmatch(name, pat.rsplit("/", 1)[-1]) for pat in pats for name in SECRET_SAMPLES)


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

    cmd = str(ti.get("command", ""))
    if SECRET_IN_CMD.search(cmd) and READ_VERBS.search(cmd):
        block("비밀 파일을 읽는 명령입니다.")

    top = git(["rev-parse", "--show-toplevel"], cwd)
    if not top:
        return
    rules = repo_rules(top)
    if rules is None:
        block(".claude/guard.toml을 읽지 못했습니다(문법 오류나 틀린 정규식). 고칠 때까지 위험 명령을 가릴 수 없습니다.")
    # bash -lc '…', eval, "$(…)", `…`처럼 셸에 글을 넘기는 명령일 때만 따옴표·치환 기호를 빈칸으로 바꾼 글에서도 찾는다
    # (넘긴 명령은 따옴표 바로 뒤에서 시작한다). 넘기지 않으면 따옴표 안은 실행이 아니라 글이다(rg 'aside repl' docs).
    # 남는 경계: bash -c "rg 'aside repl'"처럼 셸 안의 검색은 막힌다. 안전한 쪽으로 두고 더 가르지 않는다(동결).
    wraps = re.search(r"(^|[\s;&|(])(bash|sh|zsh|dash|eval)\b|\$\(|`", cmd)
    plain = re.sub(r"[\"'`]|\$\(", " ", cmd) if wraps else cmd
    for pattern, why in rules:
        if re.search(pattern, cmd) or re.search(pattern, plain):
            block("사람 승인이 필요한 명령입니다.\n규칙: %s%s" % (pattern, "\n이유: " + why if why else ""))


if __name__ == "__main__":
    main()
