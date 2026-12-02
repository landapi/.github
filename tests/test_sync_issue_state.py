import copy
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sync", ROOT / "scripts/sync_issue_state.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)
REPO = "landapi/example"


def field_event(value, actor="owner", kind="IssueFieldChangedEvent", name="Workflow"):
    return {"__typename": kind, "id": f"{name}-{value}", "actor": {"login": actor},
            "issueField": {"name": name}, "newValue": value, "value": value}


def state_event(kind, reason=None, actor="owner"):
    return {"__typename": kind, "id": kind, "actor": {"login": actor},
            "stateReason": reason}


class FakeGitHub:
    def __init__(self, workflow="Todo", state="open", reason=None, history=None):
        self.issue = {"state": state, "state_reason": reason, "updated_at": "t0"}
        self.fields = [{"issue_field_id": 123, "issue_field_name": "Priority",
                        "data_type": "single_select", "single_select_option": {"name": "High"}}]
        self.set_workflow(workflow)
        self.history = history if history is not None else [field_event(workflow)]
        self.calls = []
        self.writes = []
        self.before_write = None
        self.graph_reads = 0
        self.before_graph = None

    def set_workflow(self, value):
        self.fields = [f for f in self.fields if f["issue_field_id"] != sync.FIELD_ID]
        if value is not None:
            self.fields.append({"issue_field_id": sync.FIELD_ID, "issue_field_name": "Workflow",
                                "data_type": "single_select", "single_select_option": {"name": value}})

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        if path == "graphql":
            self.graph_reads += 1
            if self.before_graph:
                self.before_graph(self)
            return {"data": {"repository": {"issue": {"timelineItems": {
                "nodes": copy.deepcopy(self.history),
                "pageInfo": {"hasPreviousPage": False, "startCursor": None},
            }}}}}
        if method == "GET":
            return copy.deepcopy(self.fields if "issue-field-values" in path else self.issue)
        if self.before_write:
            callback, self.before_write = self.before_write, None
            callback(self)
        self.writes.append((method, path, copy.deepcopy(payload)))
        if method == "POST":
            self.set_workflow(payload["issue_field_values"][0]["value"])
            self.history.append(field_event(payload["issue_field_values"][0]["value"],
                                            "github-actions[bot]"))
        elif method == "PATCH":
            self.issue.update(payload)
            if payload["state"] == "open":
                self.issue["state_reason"] = "reopened"
            self.history.append(state_event(
                "ClosedEvent" if payload["state"] == "closed" else "ReopenedEvent",
                (self.issue.get("state_reason") or "").upper(), "github-actions[bot]"))
        else:
            raise AssertionError(f"Unexpected write: {method} {path}")
        self.issue["updated_at"] = f"t{len(self.writes)}"
        return copy.deepcopy(self.issue)


class SynchronizationTests(unittest.TestCase):
    def test_terminal_fields_close_with_correct_reason(self):
        for value, reason in [("Done", "completed"), ("Canceled", "not_planned")]:
            with self.subTest(value=value):
                api = FakeGitHub(workflow=value)
                result = sync.synchronize(api, REPO, 8)
                self.assertEqual(api.issue["state"], "closed")
                self.assertEqual(api.issue["state_reason"], reason)
                self.assertEqual(result["writes"], 1)

    def test_active_fields_reopen(self):
        for value in ("New", "Todo", "In Progress"):
            with self.subTest(value=value):
                api = FakeGitHub(workflow=value, state="closed", reason="completed")
                self.assertEqual(sync.synchronize(api, REPO, 8)["state"], "open")

    def test_direct_close_updates_only_workflow(self):
        for reason, expected in [("COMPLETED", "Done"), ("NOT_PLANNED", "Canceled")]:
            with self.subTest(reason=reason):
                api = FakeGitHub(state="closed", reason=reason.lower(),
                                 history=[field_event("Todo"), state_event("ClosedEvent", reason)])
                result = sync.synchronize(api, REPO, 8)
                self.assertEqual(result["workflow"], expected)
                self.assertEqual(api.fields[0]["single_select_option"]["name"], "High")
                self.assertEqual(api.writes[0][0], "POST")
                self.assertEqual(len(api.writes[0][2]["issue_field_values"]), 1)

    def test_reopening_terminal_workflow_uses_todo(self):
        for value in ("Done", "Canceled", None):
            with self.subTest(value=value):
                api = FakeGitHub(workflow=value, history=[state_event("ReopenedEvent")])
                self.assertEqual(sync.synchronize(api, REPO, 8)["workflow"], "Todo")

    def test_reopening_preserves_an_active_workflow(self):
        api = FakeGitHub(workflow="In Progress", history=[state_event("ReopenedEvent")])
        self.assertEqual(sync.synchronize(api, REPO, 8)["writes"], 0)

    def test_missing_or_cleared_field_does_not_change_state(self):
        for history in ([], [field_event(None, kind="IssueFieldRemovedEvent")]):
            with self.subTest(history=history):
                api = FakeGitHub(workflow=None, state="closed", history=history)
                self.assertEqual(sync.synchronize(api, REPO, 8)["result"], "skipped")
                self.assertEqual(api.writes, [])

    def test_unknown_option_and_close_reason_fail_without_writes(self):
        for api in (FakeGitHub(workflow="Surprise"),
                    FakeGitHub(history=[state_event("ClosedEvent", "DUPLICATE")])):
            with self.subTest(api=api), self.assertRaises(ValueError):
                sync.synchronize(api, REPO, 8)
            self.assertEqual(api.writes, [])

    def test_rerun_is_idempotent(self):
        api = FakeGitHub(workflow="Done")
        sync.synchronize(api, REPO, 8)
        self.assertEqual(sync.synchronize(api, REPO, 8)["writes"], 0)
        self.assertEqual(len(api.writes), 1)

    def test_latest_intent_beats_out_of_order_trigger(self):
        api = FakeGitHub(workflow="Todo", history=[field_event("Done"), field_event("Todo")])
        self.assertEqual(sync.synchronize(api, REPO, 8)["writes"], 0)
        api = FakeGitHub(workflow="Done", state="open", history=[
            state_event("ClosedEvent", "COMPLETED"), state_event("ReopenedEvent")])
        self.assertEqual(sync.synchronize(api, REPO, 8)["workflow"], "Todo")

    def test_other_fields_do_not_override_workflow_intent(self):
        api = FakeGitHub(workflow="Done", history=[
            field_event("Done"), field_event("High", name="Priority")])
        self.assertEqual(sync.synchronize(api, REPO, 8)["state"], "closed")

    def test_actions_bot_login_variants_do_not_override_user_intent(self):
        for login in ("github-actions", "github-actions[bot]"):
            with self.subTest(login=login):
                api = FakeGitHub(workflow="Todo", state="closed", reason="completed",
                                 history=[field_event("Todo"),
                                          state_event("ClosedEvent", "COMPLETED", login)])
                self.assertEqual(sync.synchronize(api, REPO, 8)["state"], "open")

    def test_change_during_prewrite_reads_is_rechecked(self):
        api = FakeGitHub(workflow="Done")
        def intervene(api):
            if api.graph_reads == 2:
                api.set_workflow("Todo")
                api.history.append(field_event("Todo"))
        api.before_graph = intervene
        result = sync.synchronize(api, REPO, 8)
        self.assertEqual(result["state"], "open")
        self.assertEqual(api.writes, [])

    def test_change_between_last_read_and_write_is_repaired(self):
        api = FakeGitHub(workflow="Done")
        def intervene(api):
            api.set_workflow("Todo")
            api.history.append(field_event("Todo"))
        api.before_write = intervene
        result = sync.synchronize(api, REPO, 8)
        self.assertEqual(result["state"], "open")
        self.assertEqual(result["workflow"], "Todo")
        self.assertEqual(result["writes"], 2)

    def test_dry_run_never_writes(self):
        api = FakeGitHub(workflow="Done")
        self.assertEqual(sync.synchronize(api, REPO, 8, True)["result"], "would_update")
        self.assertEqual(api.writes, [])

    def test_no_dependency_or_project_mutations(self):
        api = FakeGitHub(workflow="Done")
        sync.synchronize(api, REPO, 8)
        self.assertEqual([(method, path) for method, path, _ in api.writes],
                         [("PATCH", f"repos/{REPO}/issues/8")])

    def test_other_repositories_invalid_numbers_and_prs_are_rejected(self):
        for repo, num in [("someone/else", 8), (REPO, 0), (REPO, True)]:
            with self.subTest(repo=repo, num=num), self.assertRaises(ValueError):
                sync.synchronize(FakeGitHub(), repo, num)
        api = FakeGitHub()
        api.issue["pull_request"] = {}
        with self.assertRaises(ValueError):
            sync.synchronize(api, REPO, 8)

    def test_legacy_field_without_user_history_can_be_reconciled(self):
        api = FakeGitHub(workflow="Done", history=[])
        self.assertEqual(sync.synchronize(api, REPO, 8)["state"], "closed")

    def test_latest_intent_paginates_past_irrelevant_fields(self):
        class Paged:
            def request(self, method, path, payload):
                older = payload["variables"]["before"] == "older"
                return {"data": {"repository": {"issue": {"timelineItems": {
                    "nodes": [field_event("Done")] if older else [field_event("High", name="Priority")],
                    "pageInfo": {"hasPreviousPage": not older, "startCursor": "older"},
                }}}}}
        self.assertEqual(sync.latest_intent(Paged(), REPO, 8)["newValue"], "Done")


class TriggerTests(unittest.TestCase):
    def test_supported_issue_events(self):
        for action in ("field_added", "field_removed", "closed", "reopened"):
            event = {"action": action, "repository": {"full_name": REPO}, "issue": {"number": 8}}
            self.assertEqual(sync.target_from_event("issues", event, REPO, ""), 8)

    def test_unrelated_events_are_ignored(self):
        self.assertIsNone(sync.target_from_event("push", {}, REPO, ""))
        self.assertIsNone(sync.target_from_event("issues", {"action": "edited"}, REPO, ""))

    def test_manual_dispatch_number_is_validated(self):
        self.assertEqual(sync.target_from_event("workflow_dispatch", {}, REPO, "8"), 8)
        for value in ("", "0", "-1", "8; echo bad", "8.0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sync.target_from_event("workflow_dispatch", {}, REPO, value)


if __name__ == "__main__":
    unittest.main()
