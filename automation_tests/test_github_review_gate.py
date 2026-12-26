import copy
import json
import unittest
from unittest.mock import Mock

from scripts.github_review_gate import reconcile, review_decision

SHA = "a" * 40
REPO = "owner/repo"
BOT = {"login": "chatgpt-codex-connector[bot]", "__typename": "Bot"}


def collection(nodes):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": False}}


def comment(sha=SHA, status="completed", unresolved=False, author=BOT):
    summary = {"code_review": {
        "commit_sha": sha, "status": status, "has_unresolved_findings": unresolved,
    }}
    return {
        "author": author,
        "body": "<!-- codex-review-state:v1 " + json.dumps(summary) + " -->",
    }


def ready_pr():
    return {
        "headRefOid": SHA, "baseRefName": "main", "state": "OPEN",
        "isDraft": False, "reviewDecision": None,
        "headRepository": {"nameWithOwner": REPO},
        "comments": collection([comment()]),
        "reviews": collection([]), "reviewThreads": collection([]),
    }


class ReviewGateTests(unittest.TestCase):
    def assert_state(self, pr, state):
        self.assertEqual(review_decision(pr, SHA, REPO)[0], state)

    def test_success_only_current_verified_summary(self):
        self.assert_state(ready_pr(), "success")
        for c in (
            comment(sha="b" * 40),
            comment(status="in_progress"),
            comment(unresolved="false"),
            comment(author={"login": BOT["login"], "__typename": "User"}),
            comment(author=None),
        ):
            pr = ready_pr()
            pr["comments"]["nodes"] = [c]
            self.assert_state(pr, "pending")

    def test_unresolved_or_changes_requested_blocks(self):
        pr = ready_pr()
        pr["reviewThreads"]["nodes"] = [{"isResolved": False}]
        self.assert_state(pr, "failure")
        pr = ready_pr()
        pr["reviewDecision"] = "CHANGES_REQUESTED"
        self.assert_state(pr, "failure")
        pr = ready_pr()
        pr["comments"]["nodes"].append(comment(unresolved=True))
        self.assert_state(pr, "failure")

    def test_formal_change_request_overrides_clean_summary(self):
        for author in (BOT, {"login": "reviewer", "__typename": "User"}):
            with self.subTest(author=author):
                pr = ready_pr()
                pr["reviews"]["nodes"] = [{
                    "author": author, "commit": {"oid": SHA}, "state": "CHANGES_REQUESTED",
                }]
                self.assert_state(pr, "failure")
                # No clean summary must not allow a change request either.
                pr["comments"]["nodes"] = []
                self.assert_state(pr, "failure")

    def test_dismissed_change_request_does_not_block_clean_summary(self):
        pr = ready_pr()
        pr["reviews"]["nodes"] = [{
            "author": BOT, "commit": {"oid": SHA}, "state": "DISMISSED",
        }]
        self.assert_state(pr, "success")

    def test_page_incomplete_or_malformed_blocks(self):
        for field in ("reviews", "comments", "reviewThreads"):
            pr = ready_pr()
            pr[field]["pageInfo"]["hasNextPage"] = True
            self.assert_state(pr, "pending")
        pr = ready_pr()
        pr["comments"]["nodes"] = [{
            "author": BOT, "body": "<!-- codex-review-state:v1 {invalid} -->",
        }]
        self.assert_state(pr, "pending")

    def test_draft_wrong_head_or_fork_blocks(self):
        for key, value in (
            ("isDraft", True), ("headRefOid", "b" * 40),
            ("baseRefName", "dev"), ("headRepository", {"nameWithOwner": "fork/repo"}),
        ):
            pr = ready_pr()
            pr[key] = value
            self.assert_state(pr, "pending")

    def test_formal_bot_review_fallback(self):
        pr = ready_pr()
        pr["comments"]["nodes"] = []
        pr["reviews"]["nodes"] = [{
            "author": BOT, "commit": {"oid": SHA}, "state": "APPROVED",
        }]
        self.assert_state(pr, "success")
        changed = copy.deepcopy(pr)
        changed["reviews"]["nodes"][0]["state"] = "DISMISSED"
        self.assert_state(changed, "pending")
        changed = copy.deepcopy(pr)
        changed["reviews"]["nodes"][0]["commit"] = {"oid": "b" * 40}
        self.assert_state(changed, "pending")
        # A current in-progress summary must override the formal fallback.
        pr["comments"]["nodes"] = [comment(status="in_progress")]
        self.assert_state(pr, "pending")

    def make_api(self):
        api = Mock()
        api.repository = REPO
        api.open_prs.return_value = [{
            "number": 1, "head": {"sha": SHA, "repo": {"full_name": REPO}},
        }]
        api.review.return_value = ready_pr()
        api.get_pr.return_value = {
            "state": "open", "base": {"ref": "main"},
            "head": {"sha": SHA}, "draft": False,
        }
        return api

    def test_reconcile_does_not_publish_stale_head(self):
        api = self.make_api()
        api.get_pr.return_value["head"]["sha"] = "b" * 40
        self.assertEqual(reconcile(api), 0)
        api.publish.assert_not_called()

    def test_reconcile_api_error_never_succeeds(self):
        api = self.make_api()
        api.review.side_effect = OSError("unavailable")
        self.assertEqual(reconcile(api), 1)
        api.publish.assert_called_once_with(SHA, "pending", "Review information unavailable")

    def test_reconcile_shared_head_never_succeeds(self):
        api = self.make_api()
        prs = api.open_prs.return_value
        prs.append({**prs[0], "number": 2})
        self.assertEqual(reconcile(api), 0)
        api.review.assert_not_called()
        self.assertEqual(api.publish.call_count, 2)
        for call in api.publish.call_args_list:
            self.assertEqual(call.args, (SHA, "pending", "Head shared by multiple open PRs"))

    def test_reconcile_success_publishes_exact_head(self):
        api = self.make_api()
        self.assertEqual(reconcile(api), 0)
        api.publish.assert_called_once_with(SHA, "success", "Current Codex review passed")


if __name__ == "__main__":
    unittest.main()
