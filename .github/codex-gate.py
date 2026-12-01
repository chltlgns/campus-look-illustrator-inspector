#!/usr/bin/env python3
"""필수 검사 codex-review: Codex 리뷰가 PR의 지금 커밋을 P0·P1 없이 끝냈을 때만 통과. agent-ops의 bin/sync-repo가 넣는다. 손으로 고치지 않는다.

통과   지금 커밋에 대한 Codex 리뷰가 끝났고, 막는 P0·P1 스레드가 없다. 또는 사람이 '리뷰-건너뜀' 라벨을 붙였다
대기   지금 커밋을 아직 리뷰하지 않았다(커밋을 더 올렸으면 PR에 `@codex review` 댓글을 달아야 다시 리뷰한다)
실패   막는 P0·P1 스레드가 있다: 지금 커밋에 새로 달렸거나, 해결 안 됐고 지적한 줄이 그대로인(outdated 아님) 것

옛 지적이 아직 유효한지는 커밋 번호로 알 수 없다(Codex는 다시 리뷰할 때 유효한 옛 지적을 새로 쓰지 않고, 고쳐진 스레드를
닫지도 않는다). 그래서 스레드의 '해결됨'이 주인이다. 고친 쪽이 고친 커밋·시험을 답글로 달고 스레드를 해결로 닫는다.

워크플로(.github/workflows/codex-review.yml)는 main의 이 파일만 실행한다. PR의 코드를 실행하지 않는다.
"""
import json
import os
import re
import subprocess
import sys

BOT = "chatgpt-codex-connector[bot]"
SKIP = "리뷰-건너뜀"
STATE = re.compile(r"codex-review-state:v1 (\{.*?\}) -->", re.S)
BADGE = re.compile(r"\b(P[0-3]) Badge")


def is_codex(c):
    return c["user"]["login"] == BOT and c["user"].get("type") == "Bot"


def is_codex_author(a):  # GraphQL은 로그인에 [bot]을 붙이지 않는다
    return (a or {}).get("__typename") == "Bot" and (a or {}).get("login") == BOT[:-len("[bot]")]


def decide(head, labels, issue_comments, threads):
    """(상태, 설명). 상태는 success·pending·failure."""
    if SKIP in labels:
        return "success", "사람이 리뷰를 건너뜀('%s' 라벨)" % SKIP
    reviewed = False
    for c in issue_comments:
        if not is_codex(c):
            continue
        m = STATE.search(c.get("body") or "")
        if not m:
            continue
        cr = json.loads(m.group(1)).get("code_review") or {}
        if cr.get("commit_sha") == head and cr.get("status") == "completed":
            reviewed = True
    if not reviewed:
        return "pending", "Codex 리뷰 대기: 이 커밋은 아직 리뷰 전(커밋을 더 올렸으면 PR에 @codex review 댓글)"
    new, still = 0, 0
    for t in threads:
        first = ((t.get("comments") or {}).get("nodes") or [{}])[0]
        if not is_codex_author(first.get("author")):
            continue
        if (BADGE.search(first.get("body") or "") or [None, ""])[1] not in ("P0", "P1"):
            continue
        if ((first.get("originalCommit") or {}).get("oid")) == head:
            new += 1
        elif not t.get("isResolved") and not t.get("isOutdated"):
            still += 1
    if new or still:
        return "failure", "막는 P0·P1: 이 커밋에 %d건, 해결 안 된 옛 지적 %d건(고쳤으면 답글로 근거를 달고 스레드를 해결로 닫은 뒤 @codex review)" % (new, still)
    return "success", "Codex 리뷰 통과(P0·P1 없음)"


def gh(*args):
    return json.loads(subprocess.run(["gh", "api", *args], check=True, text=True, capture_output=True).stdout)


def main():
    repo, num = os.environ["REPO"], os.environ["PR"]
    pr = gh("repos/%s/pulls/%s" % (repo, num))
    head = pr["head"]["sha"]
    labels = [l["name"] for l in pr.get("labels") or []]
    issue_comments = gh("--paginate", "--slurp", "repos/%s/issues/%s/comments" % (repo, num))
    owner, name = repo.split("/")
    q = ("query($o:String!,$n:String!,$p:Int!,$endCursor:String){repository(owner:$o,name:$n){pullRequest(number:$p){"
         "reviewThreads(first:100,after:$endCursor){pageInfo{hasNextPage endCursor} nodes{"
         "isResolved isOutdated comments(first:1){nodes{author{__typename login} body originalCommit{oid}}}}}}}}")
    pages = gh("graphql", "--paginate", "--slurp", "-f", "query=" + q, "-f", "o=" + owner, "-f", "n=" + name, "-F", "p=" + str(num))
    threads = [t for page in pages for t in page["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]]
    flat = lambda pages: [c for page in pages for c in page]
    state, desc = decide(head, labels, flat(issue_comments), threads)
    subprocess.run(["gh", "api", "-X", "POST", "repos/%s/statuses/%s" % (repo, head),
                    "-f", "state=" + state, "-f", "context=codex-review", "-f", "description=" + desc[:140]],
                   check=True, capture_output=True)
    print(state, desc)


if __name__ == "__main__":
    sys.exit(main())
