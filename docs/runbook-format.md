# Runbook format

Runbooks are Markdown files with a strict YAML frontmatter. Unknown fields are rejected. The body is instruction text sent to the selected model gateway; it is not executed as shell code.

```yaml
---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types:
  - project_task
allowed_tools:
  - aws.cost.read
limits:
  max_cost_usd: 0.25
  timeout_seconds: 60
---
```

## Supported fields

| Field | Meaning |
|---|---|
| `name` | Stable runbook identifier |
| `version` | Runbook schema/content version |
| `capability` | Code-defined capability selected by the runbook |
| `trigger_tag` | Exact, case-sensitive ticket tag |
| `object_types` | Allowed normalized ticket object types |
| `allowed_tools` | Code-defined tool capabilities; never commands |
| `limits` | Cost and timeout bounds |
| `model` | Optional deployment alias such as `agent` or `agent-hard` (lowercase, at most 32 characters); never a provider model id. Chosen per runbook, never per turn, so that prompt caches stay warm |
| `decision_records` | Optional list of at most 20 unique relative Markdown paths in the knowledge repository (no `..`, no absolute path, no backslash) that the agent reads before acting |
| `steps` | Optional list of at most 30 unique single-line checklist items; every step must get a status at the end of a run |
| `mode` | `proposal` (default: write capabilities wait for a human approval) or `autonomous` |

Each execution records the exact runbook repository and full 40-character commit SHA. The declared repository must be a complete HTTPS or SSH identity with an explicit, syntactically valid forge host; hostless `owner/repository` shorthand is rejected and SSH/SCP identities require the fixed forge account `git`. DNS hosts, IP literals, default ports and bracketed IPv6 SCP forms are canonicalized by one policy shared between the adapter and application core. The local adapter verifies that identity against the canonicalized Git `origin`, requires the commit to be reachable from at least one `refs/remotes/origin/*` ref, disables Git replacement objects and lazy object fetches, resolves that commit object, and applies a 30-second wall-clock timeout plus bounded streaming output to every Git command. Tree listings are capped before parsing, each blob size is checked before reading it, and content is read through Git plumbing. Dirty or uncommitted worktree content is ignored. The repository path and CLI repository/SHA values, checkout integrity, and authenticated fetch are trusted deployment configuration; local host/filesystem compromise is outside this adapter's threat boundary.

The current code registry authorizes only:

- capability `cloud.cost.estimate`;
- tool `aws.cost.read` for that capability.

A runbook cannot introduce a new capability or tool. The adapter and application core both enforce the same code-defined capability, tool, limit, metadata, instruction, and complete repository-identity policies. `max_cost_usd` must be finite and in `(0, 5]`; `timeout_seconds` must be an integer in `[1, 1800]`. The core uses a separate gateway task and an absolute monotonic deadline; completion at or after the deadline is rejected even if the gateway suppresses cancellation. A gateway that cancels itself is normalized as a model execution error, while cancellation of the surrounding processor still propagates. The runtime must additionally impose a process-level deadline for a faulty adapter that never terminates after cancellation. Missing, invalid, negative, non-finite, or over-budget response costs are rejected. Unknown limit keys and invalid types are rejected.

A snapshot contains at most 100 runbooks and each Markdown blob is limited to 262,144 bytes before YAML construction. YAML aliases, duplicate keys, unknown frontmatter fields, blank metadata/instructions, fields such as `commands`, model provider IDs, credentials, and arbitrary executables are rejected.

The model response is validated again by the core. It must be a bounded mapping containing exactly `summary`, `assumptions`, `sources`, and an empty `mutations` list. Source links must use HTTPS without embedded credentials. A model response can never authorize an action. The final `run_id` hashes a canonical JSON object containing repository, commit, runbook name and payload digest, avoiding delimiter ambiguity.
