"""Publish a read-only Codex review decision to the exact PR head commit.

Run only from the trusted main branch workflow. CI and merging are separate.
"""
import json
import os
import re
import urllib.error
import urllib.request

CONTEXT = "codex-review-gate"
BOT_LOGINS = {"chatgpt-codex-connector", "chatgpt-codex-connector[bot]", "codex", "codex[bot]"}
SUMMARY = re.compile(r"<!--\s*codex-review-state:v1\s+(\{.*?\})\s*-->", re.S)
QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid baseRefName state isDraft reviewDecision
      headRepository { nameWithOwner }
      reviews(first: 100) {
        nodes { author { login __typename } state commit { oid } }
        pageInfo { hasNextPage }
      }
      comments(first: 100) {
        nodes { author { login __typename } body }
        pageInfo { hasNextPage }
      }
      reviewThreads(first: 100) {
        nodes { isResolved }
        pageInfo { hasNextPage }
      }
    }
  }
}
"""


def trusted_author(author):
    return (
        isinstance(author, dict)
        and author.get("__typename") == "Bot"
        and author.get("login") in BOT_LOGINS
    )


def collection(pr, name):
    data = pr.get(name)
    if not isinstance(data, dict):
        raise ValueError("Missing collection")
    page_info = data.get("pageInfo")
    nodes = data.get("nodes")
    if not isinstance(page_info, dict) or page_info.get("hasNextPage") is not False:
        raise ValueError("Incomplete review information")
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise ValueError("Invalid review information")
    return nodes


def review_decision(pr, sha, repository):
    """Return a GitHub status state and a short, non-sensitive description."""
    if not isinstance(pr, dict) or pr.get("headRefOid") != sha:
        return "pending", "PR head changed or unavailable"
    if pr.get("state") != "OPEN" or pr.get("isDraft") is not False:
        return "pending", "PR is not ready for review"
    head_repo = pr.get("headRepository")
    if (
        pr.get("baseRefName") != "main"
        or not isinstance(head_repo, dict)
        or str(head_repo.get("nameWithOwner", "")).lower() != repository.lower()
    ):
        return "pending", "PR outside supported repository or base"
    if "reviewDecision" not in pr or pr["reviewDecision"] not in (
        None, "APPROVED", "REVIEW_REQUIRED", "CHANGES_REQUESTED"
    ):
        return "pending", "Review decision unavailable"
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "failure", "Changes requested"
    try:
        threads = collection(pr, "reviewThreads")
        comments = collection(pr, "comments")
        reviews = collection(pr, "reviews")
    except ValueError:
        return "pending", "Incomplete review information"
    if any(t.get("isResolved") is not True for t in threads):
        return "failure", "Unresolved review thread"

    # GitHub can report a null aggregate reviewDecision when formal reviews
    # are not required. A current-head change request must win over a clean
    # Codex summary, regardless of whether its author is a human or a bot.
    current_reviews = [
        r for r in reviews
        if isinstance(r.get("commit"), dict)
        and r["commit"].get("oid") == sha
    ]
    if any(r.get("state") == "CHANGES_REQUESTED" for r in current_reviews):
        return "failure", "Formal changes requested"

    matching = []
    for comment in comments:
        if not trusted_author(comment.get("author")):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if "codex-review-state:v1" not in body:
            continue
        match = SUMMARY.search(body)
        if not match:
            return "pending", "Malformed Codex review summary"
        try:
            summary = json.loads(match.group(1))
        except ValueError:
            return "pending", "Malformed Codex review summary"
        code_review = summary.get("code_review") if isinstance(summary, dict) else None
        if not isinstance(code_review, dict):
            return "pending", "Incomplete Codex review summary"
        if code_review.get("commit_sha") == sha:
            matching.append(code_review)
    if matching:
        if any(s.get("has_unresolved_findings") is True for s in matching):
            return "failure", "Codex reports unresolved findings"
        if all(
            s.get("status") == "completed"
            and s.get("has_unresolved_findings") is False
            for s in matching
        ):
            return "success", "Current Codex review passed"
        return "pending", "Current Codex review pending"

    # Preserve the existing formal-review fallback for a current Codex review.
    # Change requests have already been rejected before either success path.
    current = [
        r for r in current_reviews if trusted_author(r.get("author"))
    ]
    if any(r.get("state") in ("APPROVED", "COMMENTED") for r in current):
        return "success", "Current formal Codex review passed"
    return "pending", "Awaiting current Codex review"


class GitHub:
    def __init__(self, repository, token):
        self.repository = repository
        self.token = token
        self.api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    def request(self, path, data=None):
        request = urllib.request.Request(
            self.api + path,
            data=None if data is None else json.dumps(data).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def open_prs(self):
        for page in range(1, 101):
            rows = self.request(
                f"/repos/{self.repository}/pulls?state=open&base=main&per_page=100&page={page}"
            )
            if not isinstance(rows, list):
                raise ValueError("Unexpected pull request list")
            yield from rows
            if len(rows) < 100:
                return
        raise ValueError("Too many open pull requests")

    def get_pr(self, number):
        return self.request(f"/repos/{self.repository}/pulls/{number}")

    def review(self, number):
        owner, repo = self.repository.split("/", 1)
        result = self.request("/graphql", {
            "query": QUERY, "variables": {"owner": owner, "repo": repo, "number": number}
        })
        if result.get("errors"):
            raise ValueError("GitHub review query failed")
        return result["data"]["repository"]["pullRequest"]

    def publish(self, sha, state, description):
        existing = self.request(f"/repos/{self.repository}/commits/{sha}/status")
        if any(
            s.get("context") == CONTEXT and s.get("state") == state
            and s.get("description") == description
            for s in existing.get("statuses", [])
        ):
            return
        self.request(f"/repos/{self.repository}/statuses/{sha}", {
            "context": CONTEXT, "state": state, "description": description
        })


def reconcile(api):
    failures = 0
    prs = list(api.open_prs())
    # A commit status is shared by PRs pointing to the same commit. Never
    # publish a positive decision when its head identifies multiple PRs.
    head_counts = {}
    for pr in prs:
        sha = pr["head"]["sha"]
        head_counts[sha] = head_counts.get(sha, 0) + 1
    for pr in prs:
        number = pr["number"]
        sha = pr["head"]["sha"]
        repo = (pr["head"].get("repo") or {}).get("full_name")
        if not isinstance(repo, str) or repo.lower() != api.repository.lower():
            print(f"PR #{number}: skipped unsupported head repository")
            continue
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            failures += 1
            continue
        try:
            if head_counts[sha] != 1:
                state, description = "pending", "Head shared by multiple open PRs"
            else:
                state, description = review_decision(api.review(number), sha, api.repository)
        except (OSError, ValueError, KeyError, TypeError):
            state, description = "pending", "Review information unavailable"
            failures += 1
        try:
            latest = api.get_pr(number)
            if (
                latest.get("state") != "open"
                or latest.get("base", {}).get("ref") != "main"
                or latest.get("head", {}).get("sha") != sha
            ):
                print(f"PR #{number}: head or state changed; no status posted")
                continue
            if latest.get("draft") is not False:
                state, description = "pending", "PR is not ready for review"
            api.publish(sha, state, description)
            print(f"PR #{number}: {sha[:8]} {state}: {description}")
        except (OSError, ValueError, KeyError, TypeError):
            failures += 1
            print(f"PR #{number}: could not publish review status")
    return failures


if __name__ == "__main__":
    try:
        errors = reconcile(GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"]))
    except (OSError, ValueError, KeyError, TypeError):
        print("Unable to reconcile pull requests")
        errors = 1
    raise SystemExit(1 if errors else 0)
