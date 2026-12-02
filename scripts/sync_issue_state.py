"""Synchronize LandAPI's Workflow field and issue state using GitHub CLI."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess


FIELD_ID = 48081440
ACTIVE = {"New", "Todo", "In Progress"}
TERMINAL = {"Done": "completed", "Canceled": "not_planned"}
FIELD_EVENTS = {"IssueFieldAddedEvent", "IssueFieldChangedEvent",
                "IssueFieldRemovedEvent"}
STATE_EVENTS = {"ClosedEvent", "ReopenedEvent"}
QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $before: String) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      timelineItems(last: 100, before: $before, itemTypes: [
        ISSUE_FIELD_ADDED_EVENT, ISSUE_FIELD_CHANGED_EVENT,
        ISSUE_FIELD_REMOVED_EVENT, CLOSED_EVENT, REOPENED_EVENT
      ]) {
        pageInfo { hasPreviousPage startCursor }
        nodes {
          __typename
          ... on IssueFieldAddedEvent {
            id actor { login } value
            issueField { ... on IssueFieldSingleSelect { name } }
          }
          ... on IssueFieldChangedEvent {
            id actor { login } newValue
            issueField { ... on IssueFieldSingleSelect { name } }
          }
          ... on IssueFieldRemovedEvent {
            id actor { login }
            issueField { ... on IssueFieldSingleSelect { name } }
          }
          ... on ClosedEvent { id actor { login } stateReason }
          ... on ReopenedEvent { id actor { login } }
        }
      }
    }
  }
}
"""


class GitHub:
    def request(self, method, path, payload=None):
        command = ["gh", "api", "--method", method, path,
                   "-H", "Accept: application/vnd.github+json",
                   "-H", "X-GitHub-Api-Version: 2026-03-10"]
        if payload is not None:
            command += ["--input", "-"]
        result = subprocess.run(
            command, input=json.dumps(payload) if payload is not None else None,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            check=False,
        )
        if result.returncode:
            # Do not log response bodies or tokens from the runner environment.
            raise RuntimeError(f"GitHub {method} {path} failed (exit {result.returncode})")
        data = json.loads(result.stdout)
        if isinstance(data, dict) and data.get("errors"):
            raise RuntimeError(f"GitHub {path} returned API errors")
        return data


def latest_intent(api, repository, number):
    """Use timeline order, not runner start order or second-resolution dates."""
    owner, repo = repository.split("/")
    before = None
    for _ in range(20):
        data = api.request("POST", "graphql", {
            "query": QUERY,
            "variables": {"owner": owner, "repo": repo, "number": number,
                          "before": before},
        })
        timeline = data["data"]["repository"]["issue"]["timelineItems"]
        for event in reversed(timeline["nodes"]):
            if not event:
                continue
            if (event.get("actor") or {}).get("login") in {"github-actions", "github-actions[bot]"}:
                continue
            kind = event["__typename"]
            if kind in STATE_EVENTS:
                return event
            if (kind in FIELD_EVENTS
                    and (event.get("issueField") or {}).get("name") == "Workflow"):
                return event
        page = timeline["pageInfo"]
        if not page["hasPreviousPage"]:
            return None
        before = page["startCursor"]
    raise RuntimeError("Intent history exceeded 2000 events; manual review required")


def snapshot(api, repository, number):
    path = f"repos/{repository}/issues/{number}"
    issue = api.request("GET", path)
    if "pull_request" in issue:
        raise ValueError("Pull requests are outside this automation")
    fields = api.request("GET", path + "/issue-field-values?per_page=100")
    field = next((f for f in fields if f["issue_field_id"] == FIELD_ID), None)
    workflow = None
    if field:
        if field["issue_field_name"] != "Workflow" or field["data_type"] != "single_select":
            raise ValueError("Configured Workflow field no longer matches its contract")
        workflow = (field.get("single_select_option") or {}).get("name")
        if workflow not in ACTIVE | TERMINAL.keys():
            raise ValueError("Unknown Workflow option; manual review required")
    return {
        "state": issue["state"], "reason": issue.get("state_reason"),
        "updated_at": issue["updated_at"], "workflow": workflow,
        "intent": latest_intent(api, repository, number),
    }


def desired_workflow(current):
    event = current["intent"]
    if event is None:
        # Legacy items without an observable user intent use the live Workflow.
        return current["workflow"]
    kind = event["__typename"]
    if kind == "IssueFieldRemovedEvent":
        return None  # Clearing Workflow never closes or reopens an issue.
    if kind == "ClosedEvent":
        reason = event.get("stateReason")
        if reason == "COMPLETED":
            return "Done"
        if reason == "NOT_PLANNED":
            return "Canceled"
        raise ValueError("Unsupported close reason; manual review required")
    if kind == "ReopenedEvent":
        return current["workflow"] if current["workflow"] in ACTIVE else "Todo"
    value = event.get("newValue") if kind == "IssueFieldChangedEvent" else event.get("value")
    if value not in ACTIVE | TERMINAL.keys():
        raise ValueError("Unknown Workflow intent; manual review required")
    return value


def next_change(current):
    workflow = desired_workflow(current)
    if workflow is None:
        return None
    if current["workflow"] != workflow:
        # POST updates only this field; PUT would replace other metadata.
        return ("field", {"issue_field_values": [{"field_id": FIELD_ID,
                                                   "value": workflow}]})
    if workflow in TERMINAL:
        reason = TERMINAL[workflow]
        if current["state"] != "closed" or current["reason"] != reason:
            return ("state", {"state": "closed", "state_reason": reason})
    elif current["state"] != "open":
        return ("state", {"state": "open"})
    return None


def synchronize(api, repository, number, dry_run=False):
    if not re.fullmatch(r"landapi/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Only LandAPI repositories are supported")
    if type(number) is not int or number < 1:
        raise ValueError("A positive issue number is required")
    path = f"repos/{repository}/issues/{number}"
    writes = 0
    for _ in range(8):
        current = snapshot(api, repository, number)
        change = next_change(current)
        if change is None:
            return {"result": "verified" if desired_workflow(current) else "skipped",
                    "writes": writes, "workflow": current["workflow"],
                    "state": current["state"]}
        # REST and GraphQL reads are not an atomic transaction. Recheck before
        # every write and reconcile again afterwards, including after a race.
        if snapshot(api, repository, number) != current:
            continue
        if dry_run:
            return {"result": "would_update", "writes": 0,
                    "workflow": desired_workflow(current), "next_change": change}
        kind, payload = change
        api.request("POST" if kind == "field" else "PATCH",
                    path + "/issue-field-values" if kind == "field" else path,
                    payload)
        writes += 1
    raise RuntimeError("Issue kept changing; rerun after activity settles")


def target_from_event(event_name, event, repository, manual_number):
    if event_name == "workflow_dispatch":
        if not re.fullmatch(r"[1-9][0-9]*", manual_number):
            raise ValueError("Manual dispatch requires one positive issue number")
        return int(manual_number)
    if event_name != "issues" or event.get("action") not in {
        "field_added", "field_removed", "closed", "reopened",
    }:
        return None
    if event.get("repository", {}).get("full_name") != repository:
        raise ValueError("Event repository does not match the caller")
    issue = event.get("issue", {})
    if "pull_request" in issue:
        return None
    number = issue.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("Event lacks a valid issue number")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--issue", type=int, help="Explicit single-issue reconciliation")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.repository:
        parser.error("--repository or GITHUB_REPOSITORY is required")
    number = args.issue
    if number is None:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        number = target_from_event(os.environ.get("GITHUB_EVENT_NAME"), event,
                                   args.repository, os.environ.get("ISSUE_NUMBER", ""))
    if number is None:
        print("No supported issue event; skipped")
        return
    result = synchronize(GitHub(), args.repository, number, args.dry_run)
    print(json.dumps({"repository": args.repository, "number": number, **result}))


if __name__ == "__main__":
    main()
