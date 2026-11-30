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
# 병합 API 문자열이 이 명령들의 인수로만 나오면 찾거나 보여 주는 것이라 막지 않는다. 그 밖(변수에 담기, curl, python 등)은 막는다.
# awk(system())와 sed(e 명령)는 명령을 실행할 수 있어 넣지 않는다.
READ_ONLY = {"rg", "grep", "egrep", "fgrep", "ag", "echo", "printf", "cat", "head", "tail", "less", "more", "wc", "sort", "jq"}
# 감싸개와, 그 감싸개에서 값을 받는 옵션(값 없는 옵션은 하나만 건너뛴다). timeout은 시간 인수 하나를 더 받는다.
WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "sudo": {"-u", "--user", "-g", "--group", "-p", "--prompt", "-C", "--close-from", "-D", "--chdir", "-h", "--host", "-r", "--role", "-t", "--type", "-U", "--other-user"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nohup": set(), "time": set(), "command": set(), "exec": {"-a"}, "stdbuf": {"-i", "-o", "-e"},
}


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


def _subst_end(text, i):
    """text[i]가 `$(` 다음 글자일 때, 짝이 맞는 `)`의 위치. 안쪽의 따옴표 속 괄호는 세지 않는다. 못 찾으면 끝."""
    depth, quote, n = 1, None, len(text)
    while i < n:
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 1
        elif quote == '"':
            if c == '"':
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def substitutions(text):
    """셸이 실행하는 `$( … )`와 백틱 안의 명령. 작은따옴표 안과 역슬래시를 붙인 `$(`는 실행되지 않으므로 건너뛴다(큰따옴표 안은 실행된다)."""
    out, i, quote, n = [], 0, None, len(text)
    while i < n:
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 1
        elif c == "'" and quote is None:
            quote = "'"
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif text.startswith("$(", i):
            end = _subst_end(text, i + 2)
            out.append(text[i + 2:end])
            i = end
        elif c == "`":
            end = text.find("`", i + 1)
            end = n if end < 0 else end
            out.append(text[i + 1:end])
            i = end
        i += 1
    return out


def commands_in(cmd, depth=0):
    """명령 문자열과, 그 안에서 셸에 넘기거나 치환으로 실행하는 명령 문자열들. 모두 같은 규칙으로 본다."""
    out = [cmd]
    if depth > 3:
        return out
    inner = substitutions(cmd)
    if re.search(r"<<-?\s*[A-Za-z_]", cmd):  # 따옴표 없는 heredoc 본문에서는 따옴표가 치환을 막지 않는다
        inner += [m for m in re.findall(r"\$\(([^()]*)\)", cmd) if m not in inner]
    for toks in segments(cmd):
        inner += shell_payloads(toks)
        if program(toks) == "eval":  # eval은 인수를 다시 셸 입력으로 실행한다
            inner.append(" ".join(toks[toks.index(next(t for t in toks if os.path.basename(t) == "eval")) + 1:]))
    for word in piped_into_shell(cmd):
        if word.strip() and not word.startswith("-"):
            inner.append(word)
    for payload in inner:
        if payload.strip() and payload != cmd:
            out += commands_in(payload, depth + 1)
    return out


def program(toks):
    """토막에서 실제로 실행되는 프로그램 이름. 변수 대입(X=…)과 env·sudo 같은 감싸개(그 옵션과 값까지)는 건너뛴다. 대입뿐이면 ''."""
    k = 0
    while k < len(toks):
        t = toks[k]
        name = os.path.basename(t)
        if re.match(r"^\w+=", t):
            k += 1
            continue
        if name in WRAPPERS:
            opts, k = WRAPPERS[name], k + 1
            while k < len(toks) and (toks[k].startswith("-") or (name == "env" and re.match(r"^\w+=", toks[k]))):
                k += 2 if toks[k] in opts else 1
            if name == "timeout" and k < len(toks):
                k += 1  # 시간
            continue
        return name
    return ""


def piped_into_shell(cmd):
    """`… | bash`처럼 앞 명령의 출력이 셸 입력이 되면, 앞 토막의 낱말들(그 출력일 수 있는 글). `;`·`&&` 뒤의 셸은 해당하지 않는다."""
    lex = shlex.shlex(cmd.replace("\n", " ; "), posix=True, punctuation_chars=PUNCT)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError:
        return []
    out, piped, cur, sep = [], [], [], None
    for t in toks + [";"]:
        if t and set(t) <= set(PUNCT):
            if sep in ("|", "|&") and program(cur) in SHELLS and not shell_payloads(cur):
                out += piped + [" ".join(piped)]  # 낱말 하나하나와, 이어 붙인 글(printf 'git push origin ' main)
            piped = piped + cur if t in ("|", "|&") else []  # `a | cat | bash`: 같은 파이프라인의 앞 토막을 모두 모은다
            cur, sep = [], t
        else:
            cur.append(t)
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
    """토막에 PR 병합 API(pulls/<번호>/merge, mergePullRequest)가 나오는데, 찾거나 보여 주기만 하는 명령(rg, echo 등)이 아닌지.
    gh api·curl·python 호출과 변수에 담아 두는 것(url=…/merge; curl "$url")을 모두 막는다."""
    if not API_MERGE.search(" ".join(toks)):
        return False
    prog = program(toks)
    if prog == "git" and len(toks) > 1 and any(t in ("log", "grep", "show", "diff") for t in toks[1:3]):
        return False
    return prog not in READ_ONLY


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
