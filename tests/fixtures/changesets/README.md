# Change set fixtures

Outputs of `aws cloudformation describe-change-set` for `tests/test_changeset_check.py`, in
pairs: with `--include-property-values` and without. No real data: the account id, the
API id, the suffix of the function's role, the change set and stack ids and the local path
are replaced by fake values with the same structure.

- `real-2026-12-10.*`: the change set of the manual redeploy of 2026-12-10
  (`samcli-deploy1796927283`, `sam deploy` from the maintainer's machine, ADR 0003). `Changes`
  is as AWS returned it, with the fake values. The envelope is rebuilt: the original was read
  with its `Parameters` left out and is no longer available (CloudFormation deleted it after
  the execution). `ExecutionStatus` is `AVAILABLE`, as it was before the maintainer executed
  it.
- `cd-validation-2026-12-14.*`: a change set of the CD's shape, created by hand on
  2026-12-14 with the role `anp-agent-cfn-exec`, the template as committed, the image live
  then (by digest) and `AgentCommit` `cdcheck`, then deleted without being executed
  (docs/cd-setup.md). As AWS returned it, with the fake values. Its `Metadata` differs from
  the stack's on every resource: `DockerContext` is `..`, not the absolute path `sam build`
  writes, and `sam build`'s `SamResourceId` goes away (`AskLogGroup` changes in `Metadata`
  only). It must pass: the check never compares `Metadata`.
