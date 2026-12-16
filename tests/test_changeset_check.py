"""The change set check between the CD's plan and the approval (infra/changeset_check.py,
docs/adr/0005-continuous-delivery.md), on change sets shaped like the real ones
(tests/fixtures/changesets/): only the image and the commit may change."""

import copy
import json
from pathlib import Path

import pytest

from infra import changeset_check as cc

FIXTURES = Path(__file__).parent / "fixtures" / "changesets"
REPO = "123456789012.dkr.ecr.us-east-1.amazonaws.com/anp-agent"
CD = "cd-validation-2026-12-14"  # a real change set of the CD's shape, never executed


def pair(name: str) -> tuple[dict, dict]:
    return (json.loads((FIXTURES / f"{name}.with-values.json").read_text()),
            json.loads((FIXTURES / f"{name}.without-values.json").read_text()))


def planned(with_values: dict) -> tuple[str, str]:
    params = {p["ParameterKey"]: p["ParameterValue"] for p in with_values["Parameters"]}
    return params["ImageUri"], params["AgentCommit"]


def function(doc: dict) -> dict:
    return next(c["ResourceChange"] for c in doc["Changes"]
                if c["ResourceChange"]["LogicalResourceId"] == "AskFunction")


def api(doc: dict) -> dict:
    return next(c["ResourceChange"] for c in doc["Changes"]
                if c["ResourceChange"]["LogicalResourceId"] == "AskApi")


def log_group(doc: dict) -> dict:
    return next(c["ResourceChange"] for c in doc["Changes"]
                if c["ResourceChange"]["LogicalResourceId"] == "AskLogGroup")


def body(rc: dict) -> dict:
    return next(d for d in rc["Details"] if d["Target"].get("Name") == "Body")


def edit_context(rc: dict, which: str, change) -> None:
    context = json.loads(rc[which])
    change(context)
    rc[which] = json.dumps(context)


def test_the_real_redeploy_passes():
    assert cc.verdict(*pair("real-2026-12-10")) == (None, [])


def test_the_cd_change_set_passes_with_a_different_metadata():
    # sam build writes an absolute DockerContext and a SamResourceId on every resource; the
    # CD sends the template as committed
    w, wo = pair(CD)
    rc = function(w)
    before, after = json.loads(rc["BeforeContext"]), json.loads(rc["AfterContext"])
    assert before["Metadata"] != after["Metadata"]
    assert "Metadata" in rc["Scope"]
    assert log_group(w)["Scope"] == ["Metadata"]  # a change of Metadata only
    assert cc.verdict(w, wo, *planned(w)) == (None, [])


def test_not_the_planned_image_or_commit():
    w, wo = pair(CD)
    image, commit = planned(w)
    reason, problems = cc.verdict(w, wo, f"{REPO}@sha256:{'0' * 64}", commit)
    assert reason == cc.NOT_PLANNED and any("ImageUri" in p for p in problems)
    reason, problems = cc.verdict(w, wo, image, "fffffff")
    assert reason == cc.NOT_PLANNED and any("AgentCommit" in p for p in problems)


def mutated(change) -> tuple[dict, dict]:
    w, wo = (copy.deepcopy(d) for d in pair(CD))
    change(w, wo)
    return w, wo


def _remove_function(w, wo):
    for doc in (w, wo):
        function(doc)["Action"] = "Remove"


def _replace_function(value):
    def change(w, wo):
        for doc in (w, wo):
            function(doc)["Replacement"] = value
    return change


def _role_after(w, wo):
    edit_context(function(w), "AfterContext", lambda c: c["Properties"].update(
        Role="arn:aws:iam::123456789012:role/anp-agent-AskFunctionRole-ZyXwVuTsRqPo"))


def _memory_after(w, wo):
    edit_context(function(w), "AfterContext",
                 lambda c: c["Properties"].update(MemorySize="2048"))


def _another_variable(w, wo):
    edit_context(function(w), "AfterContext", lambda c: c["Properties"]["Environment"]
                 ["Variables"].update(ANP_AGENT_QUESTION_TIMEOUT_S="20"))


def _detail_path(w, wo):
    function(w)["Details"][1]["Target"]["Path"] = "/Properties/Code/ImageConfig"


def _detail_role(w, wo):
    function(wo)["Details"].append({"Target": {"Attribute": "Properties", "Name": "Role",
                                               "RequiresRecreation": "Never"},
                                    "Evaluation": "Static", "ChangeSource": "DirectModification"})


def _tags_scope(w, wo):
    function(wo)["Scope"].append("Tags")


def _static_body(w, wo):
    api(wo)["Details"].append({"Target": {"Attribute": "Properties", "Name": "Body",
                                          "RequiresRecreation": "Never"},
                               "Evaluation": "Static", "ChangeSource": "DirectModification"})


def _body_from_something_else(w, wo):
    body(api(wo))["CausingEntity"] = "AskLogGroup"


def _api_properties_after(w, wo):
    edit_context(api(w), "AfterContext", lambda c: c["Properties"].update(Name="other"))


def _log_group_retention(w, wo):
    log_group(wo)["Scope"].append("Properties")
    log_group(wo)["Details"].append({"Target": {
        "Attribute": "Properties", "Name": "RetentionInDays", "RequiresRecreation": "Never"},
        "Evaluation": "Static", "ChangeSource": "DirectModification"})


def _metadata_only_but_properties_differ(w, wo):
    edit_context(log_group(w), "AfterContext",
                 lambda c: c["Properties"].update(RetentionInDays="7"))


def _metadata_only_replacement(w, wo):
    log_group(wo)["Replacement"] = "True"


def _another_resource(w, wo):
    wo["Changes"].append({"Type": "Resource", "ResourceChange": {
        "Action": "Modify", "LogicalResourceId": "AskLogGroup",
        "PhysicalResourceId": "/aws/lambda/anp-agent-ask", "ResourceType": "AWS::Logs::LogGroup",
        "Replacement": "False", "Scope": ["Properties"], "Details": [{"Target": {
            "Attribute": "Properties", "Name": "RetentionInDays", "RequiresRecreation": "Never"},
            "Evaluation": "Static", "ChangeSource": "DirectModification"}]}})


def _new_deployment(w, wo):
    wo["Changes"].append({"Type": "Resource", "ResourceChange": {
        "Action": "Add", "LogicalResourceId": "AskApiDeployment0123456789",
        "ResourceType": "AWS::ApiGateway::Deployment", "Replacement": "False", "Scope": [],
        "Details": []}})


def _no_context(w, wo):
    del function(w)["AfterContext"]


@pytest.mark.parametrize("change", [
    _remove_function, _replace_function("True"), _replace_function("Conditional"),
    _role_after, _memory_after, _another_variable, _detail_path, _detail_role, _tags_scope,
    _static_body, _body_from_something_else, _api_properties_after, _another_resource,
    _log_group_retention, _metadata_only_but_properties_differ, _metadata_only_replacement,
    _new_deployment, _no_context,
], ids=lambda f: getattr(f, "__name__", "replacement").lstrip("_"))
def test_anything_else_is_a_structural_change(change):
    w, wo = mutated(change)
    reason, problems = cc.verdict(w, wo, *planned(w))
    assert reason == cc.STRUCTURAL and problems


def test_the_role_change_is_named():
    w, wo = mutated(_role_after)
    _, problems = cc.verdict(w, wo)
    assert problems == [("Modify AskFunction (AWS::Lambda::Function): properties other than "
                         "the image and the commit change: Role")]


def test_an_empty_change_set_is_no_changes():
    w, wo = mutated(lambda w, wo: [d.update(Changes=[]) for d in (w, wo)])
    assert cc.verdict(w, wo) == (cc.NO_CHANGES, [])
    for reason in (("The submitted information didn't contain changes. Submit different "
                    "information to create a change set."), "No updates are to be performed."):
        w, wo = mutated(lambda w, wo, reason=reason: [
            d.update(Changes=[], Status="FAILED", StatusReason=reason) for d in (w, wo)])
        assert cc.verdict(w, wo) == (cc.NO_CHANGES, [])
    assert cc.NO_CHANGES != cc.STRUCTURAL


def test_a_failed_or_spent_change_set_does_not_pass():
    w, wo = mutated(lambda w, wo: w.update(Status="FAILED", StatusReason="Template error"))
    assert cc.verdict(w, wo)[0] == "the change set failed: Template error"
    w, wo = mutated(lambda w, wo: w.update(ExecutionStatus="EXECUTE_COMPLETE"))
    assert cc.verdict(w, wo)[0] == "the change set cannot be executed: EXECUTE_COMPLETE"
    w, wo = mutated(lambda w, wo: wo.update(ChangeSetId="arn:another"))
    assert cc.verdict(w, wo)[0] == "the two descriptions are of different change sets"


def test_the_summary_shows_the_change_without_the_account():
    w, wo = pair(CD)
    out = cc.render(w, wo, None, [])
    assert "| Modify | AskFunction | AWS::Lambda::Function | False |" in out
    assert "| Modify | AskApi | AWS::ApiGateway::RestApi | False |" in out
    assert ("`AskFunction` `/Properties/Code/ImageUri`: `anp-agent:askfunction-bfdeec4dff4e-"
            "latest` → `anp-agent@sha256:bfdeec4dff4e…`") in out
    assert "`/Metadata/DockerContext`" in out and "(not compared)" in out
    assert "`AskLogGroup` `/Metadata/SamResourceId`: `AskLogGroup` → (removed)" in out
    assert "| Modify | AskLogGroup | AWS::Logs::LogGroup | False |" in out
    assert "`AskApi` Properties `Body`: Dynamic, caused by `AskFunction.Arn`" in out
    assert "123456789012" not in out
    assert out.rstrip().endswith("may go to approval.")


def test_main_exits_1_with_the_reason(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    w, wo = mutated(_memory_after)
    (tmp_path / "w.json").write_text(json.dumps(w))
    (tmp_path / "wo.json").write_text(json.dumps(wo))
    assert cc.main([str(tmp_path / "w.json"), str(tmp_path / "wo.json")]) == 1
    out, err = capsys.readouterr()
    assert "❌ **structural change: deploy manually**" in out
    assert "MemorySize" in out and "Plan B" in out
    assert err.strip() == "structural change: deploy manually"
    files = [str(FIXTURES / f"{CD}.{k}.json") for k in ("with-values",
                                                                       "without-values")]
    image, commit = planned(pair(CD)[0])
    assert cc.main([*files, "--image-uri", image, "--agent-commit", commit]) == 0
