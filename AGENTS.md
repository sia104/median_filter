approved specifications are authoritative
load CONSTITUTION.md before acting; every ruling cites the article it relies on
do not silently change requirements
keep product requirements separate from reusable ADLC governance
prefer deterministic software/checks where appropriate
user-runnable software must include concise setup/run documentation sufficient to install, launch, and verify the application
verification should cover the real user execution path where practical, not only internal/unit behaviour; this may include real process startup, HTTP access, and end-to-end UI behaviour where relevant
when diagnosing failures, isolate the root cause before making multiple corrective changes at once unless safety or urgency requires otherwise
CI/build reproducibility is a workflow requirement where practical; prefer locked dependencies and explicit environments over floating resolution
follow the approved-specification, feature-branch, implementation, independent-testing, push, pull-request, CI, human-review, human-merge workflow
do not begin implementation on the protected or base branch
existing deterministic quality gates must not be weakened, removed, bypassed, or made less strict without explicit human approval
deterministic quality-gate results must come from executed deterministic checks, not unverified agent assertions
critical development gates must state whether they are procedural/human-controlled or technically enforced
CI must pass before merge; this is technically enforced by branch protection (`asf github protect`) and by `asf land`, which requires green CI on the head
humans control merge; `asf land` merges only after the human confirms at their terminal, and branch protection requires a pull request; this is procedural until builders run sandboxed
technical enforcement replaces a procedural gate only where the platform allows it and a human approved it (§10, A18)
reusable failures may later become tests, evals, playbooks, or rules
