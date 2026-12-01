#!/usr/bin/env python3
"""필수 검사 codex-review: Codex 리뷰가 PR의 지금 커밋을 P0·P1 없이 끝냈을 때만 통과. agent-ops의 bin/sync-repo가 넣는다. 손으로 고치지 않는다.

통과   지금 커밋에 대한 Codex 리뷰가 끝났고, 그 커밋에 단 P0·P1 줄 댓글이 없다. 또는 사람이 '리뷰-건너뜀' 라벨을 붙였다
대기   지금 커밋을 아직 리뷰하지 않았다(커밋을 더 올렸으면 PR에 `@codex review` 댓글을 달아야 다시 리뷰한다)
실패   지금 커밋에 P0·P1 줄 댓글이 있다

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


def decide(head, labels, issue_comments, review_comments):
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
    bad = [c for c in review_comments
           # 지적이 쓰인 커밋은 original_commit_id다. commit_id는 GitHub가 옛 댓글을 새 커밋으로 옮겨 붙일 때 바뀐다.
           if is_codex(c) and c.get("original_commit_id") == head
           and (BADGE.search(c.get("body") or "") or [None, ""])[1] in ("P0", "P1")]
    if bad:
        return "failure", "이 커밋에 P0·P1 %d건: 고쳐서 push한 뒤 PR에 @codex review 댓글" % len(bad)
    return "success", "Codex 리뷰 통과(P0·P1 없음)"


def gh(*args):
    return json.loads(subprocess.run(["gh", "api", *args], check=True, text=True, capture_output=True).stdout)


def main():
    repo, num = os.environ["REPO"], os.environ["PR"]
    pr = gh("repos/%s/pulls/%s" % (repo, num))
    head = pr["head"]["sha"]
    labels = [l["name"] for l in pr.get("labels") or []]
    issue_comments = gh("--paginate", "--slurp", "repos/%s/issues/%s/comments" % (repo, num))
    review_comments = gh("--paginate", "--slurp", "repos/%s/pulls/%s/comments" % (repo, num))
    flat = lambda pages: [c for page in pages for c in page]
    state, desc = decide(head, labels, flat(issue_comments), flat(review_comments))
    subprocess.run(["gh", "api", "-X", "POST", "repos/%s/statuses/%s" % (repo, head),
                    "-f", "state=" + state, "-f", "context=codex-review", "-f", "description=" + desc[:140]],
                   check=True, capture_output=True)
    print(state, desc)


if __name__ == "__main__":
    sys.exit(main())
