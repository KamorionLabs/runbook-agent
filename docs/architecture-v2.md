# Architecture v2: event-driven, bounded agent loop

Status: proposed. The v1 contracts stay; this document describes what changes.

## Goal

A tag on a ticket, or a pull request waiting for review, starts an agent that checks whether a runbook covers the request, follows it step by step with the decision records it cites, and does nothing more and nothing less than the runbook allows. The same engine runs on any Kubernetes cluster and with any LLM provider.

## Flow

```text
ticketing workflow (tag added) / forge service hook (pull request)
  -> public endpoint behind a WAF and an API key
  -> queue (with a dead-letter queue)
  -> KEDA ScaledJob: one Kubernetes Job per message
  -> pod with a sandbox runtime class (one microVM per Job)
       1. parse the event (identifiers only, never content)
       2. re-read the object from its source API
       3. deterministic dispatch: select the runbook by trigger and object type, no LLM
       4. bounded agent loop: the only tools are the runbook's declared capabilities
       5. deterministic check: every runbook step has a status, actions taken = actions declared
       6. publish the report on the ticket or pull request, write the audit record
  -> egress through an agent gateway only (network policy)
```

The cluster exposes nothing: it pulls from the queue. The ticketing platform stays the source of state; the queue only transports identifiers.

## Changes from v1

| Topic | v1 | v2 |
|---|---|---|
| Trigger | CronJob polling the ticketing API | Push: queue + KEDA ScaledJob, one message per Job |
| Sources | ITSM tickets | ITSM tickets and pull requests (`pull_request` object type) |
| Execution | one structured model call | an agent loop whose tools are generated from the capability registry |
| Writes | none | bounded write capabilities, first in proposal mode (a human approves by a tag) |
| Isolation | standard pod | sandbox runtime class (for example `isolated-sandbox` on EKS, Kata on AKS) |
| Egress | not covered | network policy; the agent gateway injects credentials and filters tools |
| Model | Bedrock adapter | provider-agnostic agent framework behind `ModelGateway` |

## Event contract

`runbook_agent.contracts.events` defines the queue message. It carries identifiers only:

```json
{
  "version": "1",
  "source": "freshservice",
  "object_type": "itsm_ticket",
  "object_id": "12345",
  "trigger": "AgentRunbook",
  "actor_id": "1234567890",
  "occurred_at": "2026-12-19T08:00:00Z"
}
```

- Unknown keys, duplicate keys, oversize bodies and secret-like values are rejected.
- `object_id` is a positive integer for Freshservice and `<project-guid>/<repository-guid>/<pull-request-id>` for Azure DevOps: no names, no free text.
- `actor_id` lets the engine drop events caused by its own identity, so that its writes do not trigger it again.
- The deduplication key hashes the canonical event without the actor.

## Two barriers for "nothing more"

1. **Engine**: a runbook selects capabilities from a registry defined in code; the agent receives only those tools, and a pre-execution hook refuses any other call.
2. **Network**: the agent gateway is the only route out. It holds the provider credentials and applies a tool policy derived from the same declaration, so a bypassed engine still cannot call anything else.

"Nothing less" is enforced after the loop: the runbook's steps become a checklist and the run fails if a step has no status (done, impossible, or stop condition reached).

## LLM independence and token economy

The agent loop must not depend on one provider: an AI gateway may sit in front of every model later. Requirements:

- the framework speaks each provider's native protocol through the gateway (Anthropic Messages, Bedrock Converse) so that cache markers survive; OpenAI-compatible providers cache implicitly;
- prompt prefix ordered for caching and shared by every run of one runbook: sorted tools, engine rules, runbook, cited decision records, then the event-specific content last; no timestamps or identifiers in instructions; canonical JSON;
- the model is chosen per runbook through an alias, never per turn;
- cached and uncached input tokens are recorded in the audit; an alert below 80 % cache reads is a deployment concern;
- no prompt rewriting or compaction on agent routes.

Pydantic AI is the candidate framework: provider-agnostic, unified prompt caching, tool hooks, approval-gated tools and an MCP client. It stays behind `ModelGateway`; nothing else in the core imports it.

## What the engine delegates to Pydantic AI

The engine uses the framework wherever it already enforces a constraint, and adds code only
for what the framework cannot express.

| Constraint | Who enforces it |
|---|---|
| Only the runbook's tools are visible to the model | Pydantic AI: the agent is built with exactly those tools |
| Total model requests and tool calls | Pydantic AI `UsageLimits` |
| Structured, bounded final report | Pydantic AI `output_type` validation |
| Human approval of write tools in proposal mode | Pydantic AI `requires_approval`, `DeferredToolRequests` and `DeferredToolResults`; the run stops on the exact call and resumes from its serialized history |
| Prompt caching markers per provider | Pydantic AI `Caching` capability |
| Tool bound to the event's single object | Engine: tools take no object id |
| Write budget, secret-like write arguments, audit of executed calls | Engine `ToolGuard` |
| Every runbook step reported, in order ("nothing less") | Engine `check_report` |
| Event matches the runbook, capability served by the right processor | Engine |

## Model routes

A runbook names an alias (`model: agent-hard`). The deployment maps each alias to one route,
in a JSON file that never holds a credential:

| Provider | Auth | Use |
|---|---|---|
| `bedrock` | cloud identity (EKS Pod Identity) | Claude and others on AWS |
| `anthropic-foundry` | Entra workload identity (scope `https://ai.azure.com/.default`), key file or gateway | Claude on Microsoft Foundry, from AKS |
| `azure-openai` | Entra workload identity, key file or gateway | Azure OpenAI and other Foundry deployments |
| `anthropic` | key file or gateway | Anthropic API, or a gateway speaking its protocol |
| `openai-compatible` | key file or gateway | any OpenAI-compatible endpoint or gateway |

With `auth: gateway` the engine sends a placeholder key and the agent gateway injects the
real credential. Plain HTTP is accepted only to an in-cluster service name.

## Two deployment profiles: EKS and AKS

The engine is the same image on both clusters. Only the adapters behind its ports change:

| Port | EKS profile | AKS profile |
|---|---|---|
| Queue (one message per Job, DLQ) | SQS + redrive policy, KEDA `aws-sqs-queue` | Service Bus queue + `MaxDeliveryCount`, KEDA `azure-servicebus` |
| Claims, audit, pending runs | S3 (conditional writes, SSE-KMS) | Blob Storage (conditional writes, encryption at rest) |
| Cloud identity | EKS Pod Identity | Entra workload identity |
| Entra token (Foundry, Azure DevOps) | IAM outbound identity federation: STS signs a token for the pod's role, Entra trusts it through a federated credential | native workload identity |
| Models | Bedrock, or Foundry through the Entra token | Foundry (Claude or Azure OpenAI) |
| Isolation | Nitro Sandboxes `RuntimeClass` | Kata (pod sandboxing) `RuntimeClass` |

Claims and audits only need create-if-absent and replace-if-unchanged (ETag), which both
object stores provide. Service Bus abandons a message to retry it; SQS lets its visibility
timeout expire, which doubles as a backoff.

## Delivery rules of one Job

One KEDA Job handles one SQS message (`application/handle_message.py`):

1. Never repeat a change. A run that may have executed a write is never retried; a pod
   killed mid-run leaves its claim in `claimed` and later deliveries are dropped.
2. Retry what is safe. A provider, network or timeout failure before any write leaves the
   message in the queue; SQS redelivers it, then the redrive policy moves it to the DLQ.
   Each delivery has its own claim (`<dedupe key>-<receive count>`).
3. Drop what can never succeed. Invalid events, events caused by the agent itself and
   contract violations are audited and deleted.

No failure may loop through the autoscaler, even unwatched:

- the message is received before anything that needs the network, the checkout or the
  model; a failure afterwards leaves it to the queue, which redelivers it after the
  visibility timeout and moves it to the dead-letter queue after `maxReceiveCount`
  deliveries;
- a failed checkout does not fail the init container (`--defer-failure`): it empties the
  checkout and the handler fails after receiving, under the rule above. A failing init
  container would leave the message unread, and KEDA would start a Job for it at every
  polling interval;
- a failure before the message is received (configuration, identity) waits
  `RUNBOOK_AGENT_STARTUP_BACKOFF_SECONDS` (300 by default) before exiting: KEDA counts the
  Job as running meanwhile;
- the SQS trigger counts visible messages only (`scaleOnInFlight: "false"`): a message held
  by a Job or waiting for its visibility timeout starts no Job.

In proposal mode a run that asks for writes is saved under `pending/` (one encrypted object
per ticket or pull request, refused after 7 days) and stops. A decision tag on the same
object (`approve_tag` or `reject_tag`, optionally restricted to listed approvers) resumes
it, only if the runbooks are still at the same commit. The SQS visibility timeout must be
longer than the longest runbook `timeout_seconds`.

## Cloud and Kubernetes reads

`cloud.read` and `kubernetes.read` give any runbook read access to live infrastructure,
behind provider-neutral ports (AWS and EKS adapters today). The configuration names the
targets; the model only picks a name from that list, shown in the tool description:

```json
"cloud": {"aws": {"accounts": {"prd": {"role_arn": "arn:aws:iam::<account>:role/<read role>"}}}},
"kubernetes": {"clusters": {"prd": {"provider": "eks", "name": "<cluster>", "account": "prd"}}}
```

- AWS: the pod identity assumes the account's role (15 minutes, cached). Only read operations
  are callable (`describe_*`, `get_*`, `list_*`, `lookup_*`, `search_*`, `batch_get_*`,
  `batch_describe_*`), never STS or SSO portal calls nor anything that returns tokens,
  credentials, passwords, secret values, decrypted data, presigned URLs or downloads.
  The role's IAM policy (for example `ReadOnlyAccess`) remains the real boundary.
- Kubernetes: a token of the cluster account's role (EKS access entry), `get` or `list`
  of any resource except Secrets and service account tokens, and the last 300 lines of one
  named pod's log.
- Responses drop managed fields and request metadata, are capped at 150,000 characters and
  pass through secret redaction. Refusals and API errors go back to the model as text.

## Pull request review

The `pull_request.review` capability is forge-agnostic: the engine sees a `PullRequestPort`
(Azure DevOps today) and provider-neutral data (repository, author, branches, head commit,
draft, state). Its tools:

| Tool | Effect |
|---|---|
| `pull_request.read` | metadata, head commit, changed files and bounded diff, plus `approval_allowed` |
| `pull_request.checks` | merge requirements and CI results, with whether each blocks the merge |
| `pull_request.discussion` | human review threads, open or resolved |
| `pull_request.file` | one repository file at the current head |
| `pull_request.comment` | a comment about the reviewed head commit; `resolved: true` for a summary that must not hold the merge back |
| `pull_request.vote` | `approve`, `wait_for_author` or `no_vote`, for the head commit the model reviewed |

What code enforces, whatever the runbook says:

- **Approval scope.** `pull_requests.approve` in the configuration lists whose pull requests
  an approval may let through: `authors` (id or login), `repositories` and `target_branches`
  (shell patterns); every non-empty list must match. Without it the agent never approves.
  Drafts, closed pull requests and the agent's own are always out of scope. An approve vote
  outside the scope stops the run.
- **Reviewed commit.** A vote and a comment name the head commit they judge; the head is
  checked right before each write, and if the pull request has moved nothing is published:
  the new commit is reviewed on its own event.
- **One review per commit.** The first event that reaches a revision claims it in the state
  store; other events for that revision are duplicates, retries of the same event are not.

Findings go in open comments with `wait_for_author`; an approval comes with a resolved
summary comment so that "all comments resolved" policies do not block the merge.

## Configuration of `runbook-agent-handle`

One JSON file (`RUNBOOK_AGENT_CONFIG`, usually a ConfigMap) plus the model routes file. It
names secret files, never secrets. The runbook repository is checked out at
`runbooks.commit_sha` by an init container, or, when `commit_sha` is absent, at the head of
`runbooks.branch` for each run: the runbooks and decision records then always follow the
branch, and the commit taken is the run's snapshot, recorded in its audit. The engine checks
the origin and the commit, reads runbooks from `runbooks.path` and decision records from the
checkout root. Following a branch hands the agent's behaviour to whoever can push to it: the
agent's own tools never write the runbook path or the decision records.

```json
{
  "profile": "eks",
  "region": "eu-central-1",
  "queue": {"url": "https://sqs.eu-central-1.amazonaws.com/<account>/<queue>"},
  "storage": {"bucket": "<bucket>", "kms_key_id": "arn:aws:kms:<region>:<account>:alias/<key>"},
  "runbooks": {"repository": "<origin url>", "commit_sha": "<40 hex>", "checkout_dir": "/work/runbooks", "path": "runbooks", "branch": "main", "auth": "ssh"},
  "model_routes_file": "/etc/runbook-agent/models.json",
  "approvals": {"approve_tag": "AgentApproved", "reject_tag": "AgentRejected", "approver_ids": []},
  "agent_actor_ids": ["<agent id in Freshservice>", "<agent id in Azure DevOps>"],
  "entra": {"mode": "aws-outbound-federation", "tenant_id": "<tenant>", "client_id": "<app>"},
  "freshservice": {"base_url": "https://<domain>.freshservice.com", "api_key_file": "/var/run/secrets/fresh/api-key", "statuses": {"pending": 3}},
  "azure_devops": {"organization_url": "https://dev.azure.com/<org>", "reviewer_id": "<agent identity id>"},
  "pull_requests": {"approve": {"authors": ["<login>"], "target_branches": ["main"]}}
}
```

Only Markdown files are checked out: runbooks and decision records are Markdown, and a
repository that also holds decks, images or notes in other formats stays within the size
policy (5,000 files, 1 MiB each, 50 MiB in all). `runbooks.include` limits them to listed
directories, which must contain `runbooks.path`.

The init container runs `runbook-agent-checkout`. `runbooks.auth` is `ssh` (deploy key and
known hosts mounted in the init container, the key copied to a private file for OpenSSH) or
`entra`: `runbook-agent-checkout` gets a token of the agent's
Entra identity for `runbooks.token_scope` (Azure DevOps when absent) and fetches the https
repository with it as an HTTP header, never on the command line or in the remote URL, with
redirects refused. No Git secret exists; the identity needs read access to the repository.

`storage.kms_key_id` is optional: without it objects are written with the AWS managed `aws/s3`
key; with it, with that customer managed key, so that only the agent role can read pending runs.

On AKS: `"profile": "aks"`, `"queue": {"namespace": "<ns>.servicebus.windows.net", "name": "<queue>"}`,
`"storage": {"account_url": "https://<account>.blob.core.windows.net", "container": "<container>"}`
and `"entra": {"mode": "workload-identity"}`. The process handles one message and exits:
`0` when the message was handled (completed, waiting for approval, rejected, duplicate or
retried), `1` when a run failed after a write or the Job could not start.

## Helm chart

`charts/runbook-agent` renders, for either profile, a KEDA `ScaledJob` (one Job per message,
`backoffLimit: 0`: retries belong to the queue), its `TriggerAuthentication`, the agent
configuration, a `ServiceAccount` and a `NetworkPolicy`. Queue, storage and runbook commit are
declared once in the values; the chart derives the KEDA trigger, the agent configuration and
the init container from them. `charts/runbook-agent/ci/` holds one example per profile.

The pod runs as a non-root user with a read-only root filesystem, no Kubernetes API token and
no capabilities. The Git key (`runbooks.auth: ssh`) is mounted in the init container only;
with `runbooks.auth: entra` there is none. The agent container reads the checkout read-only. The NetworkPolicy allows DNS (and the Pod Identity agent on
EKS) and nothing else until `networkPolicy.egress` opens the gateway and the Git host.

What the cluster must provide:

| | EKS | AKS |
|---|---|---|
| Scaler | KEDA; its identity may read the queue attributes (`sqs:GetQueueAttributes`) | KEDA (add-on); its identity may read the queue's message count |
| Sandbox | `RuntimeClass` `isolated-sandbox`: Auto Mode, or a Nitro Sandbox AMI in a Karpenter `EC2NodeClass` and `NodePool` | pod sandboxing node pool, `RuntimeClass` `kata-vm-isolation` |
| Workload identity | Pod Identity association: receive and delete on the queue, get, put and delete on the bucket, KMS for SSE-KMS, `bedrock:InvokeModel` for Bedrock routes, `sts:GetWebIdentityToken` for Entra | federated credential on the service account; Service Bus Data Receiver, Storage Blob Data Contributor, access to the Foundry resource |
| Secrets | Git key and known hosts (unless `runbooks.auth: entra`), Freshservice key, for example through External Secrets from Secrets Manager | same, from Key Vault |

## Slices

1. Event contract and `pull_request` object type (this branch).
2. Runbook frontmatter v2: model alias, cited decision records, write capabilities, steps.
3. Agent executor behind `ModelGateway` with registry-generated tools and the refusal hook; offline tests.
4. One-message entry point for KEDA (receive first, process, delete; failures go back to the queue then the dead-letter queue, never through a loop of Jobs).
5. Azure DevOps pull-request adapter (read, checks, discussion, files, comment, vote) and
   the configurable approval scope.
6. Helm chart: ScaledJob, runtime class, network policy, gateway values.

## Non-goals

- Automatic merge or deployment.
- Approvals outside the configured scope.
- General-purpose shell or HTTP tools for the model, or writes to cloud or cluster APIs.
- Customer-specific logic, identifiers, or runbooks in this repository.
