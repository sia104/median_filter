+++
# ASF workflow configuration (default bundled with the ASF core).
#
# A project overrides this by committing its own `.asf/WORKFLOW.md`. Tier
# computation always uses the union of: the non-removable floor built into
# `risk.py`, this configuration as it exists on the base branch, and the
# configuration in the working tree. A change therefore cannot lower its own
# tier by editing configuration; removing a default takes effect only after
# the edit has landed on the base branch.
#
# Pattern rules (case-insensitive, repo-relative POSIX paths):
#   - a pattern without "/" matches any single path segment at any depth;
#   - a pattern with "/" is anchored at the repository root;
#   - "*" and "?" match within one segment, "**" matches any number of segments.

[risk.high_risk_paths]
auth = ["*auth*", "*login*", "*passw*", "*credential*", "*permission*"]
payments = ["*payment*", "*billing*", "*checkout*", "*invoice*", "*stripe*"]
crypto = ["*crypt*", "*cipher*", "*signing*", "*.pem", "*.key", "*.p12", "*secret*"]
migrations = ["*migrat*", "alembic", "*.sql"]
infra-deploy = [
  "*deploy*",
  "infra",
  "infrastructure",
  "terraform",
  "*.tf",
  "*.tfvars",
  "k8s",
  "kubernetes",
  "helm",
  "charts",
  "Chart.yaml",
  "kustomization.y*ml",
  "Kustomization",
  "kustomize",
  "ansible",
  "Dockerfile*",
  "*compose*.y*ml",
  "Procfile",
  "fly.toml",
  "vercel.json",
  "netlify.toml",
]
ci = [
  ".github/**",
  ".gitlab-ci.yml",
  ".gitlab/**",
  ".circleci/**",
  "Jenkinsfile",
  ".buildkite/**",
  "azure-pipelines.yml",
  ".azure-pipelines/**",
  "bitbucket-pipelines.yml",
  ".travis.yml",
  "appveyor.yml",
  ".drone.yml",
  "cloudbuild.y*ml",
  "buildspec.y*ml",
]
asf-config = [".asf/**"]
factory-code = [".adlc/**", ".codex/**", ".claude/**", ".agents/**", "AGENTS.md", "CLAUDE.md"]
releases = ["*release*", "fastlane", "eas.json", ".goreleaser*"]

[risk]
# Labels can only raise the tier; no label lowers it.
high_risk_labels = ["high-risk", "security", "release", "infra", "migration", "breaking-change"]
# Landing targets (base branches) that are always high risk.
high_risk_targets = ["release/*", "release-*", "releases/*", "prod", "production"]

[review]
# Pull-request size budget (§15.4): changed lines from the merge base with the
# base branch, excluding the paths below (lockfiles).
max_changed_lines = 2000
size_exclude = ["*.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum", "Package.resolved"]
# Only these severities trigger another review round; others are follow-ups.
blocking_severities = ["P0", "P1"]

[review.rounds]
# Review-round caps per tier (§7, §15.4); hitting a cap escalates.
low = 3
high = 6

# Reviewer tiers (§15.4): early rounds may use the light reviewer; the round
# that declares a change clean must use the strong one.
[review.reviewers.light]
provider = "codex"
model = "gpt-6.2-sol"
effort = "medium"

[review.reviewers.strong]
provider = "codex"
model = "gpt-6.2-sol"
effort = "xhigh"

[usage]
# Pause new agent turns (enter waiting-usage) at this fraction of a
# subscription window (§15.4).
pause_at = 0.9
+++

# ASF workflow configuration

The TOML front matter above is the machine-readable configuration read by
`asf tier`. Everything below the closing `+++` is human documentation.

Public-repository first publication is always high risk: `asf` treats a change
as high risk when the configured repository visibility is `public` and the base
branch has not yet been published to `origin`.
