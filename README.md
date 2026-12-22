# Runbook Agent

Runbook Agent is a reusable, runbook-governed automation engine for ticket-driven cost analysis and pull-request generation.

It is intentionally independent from any customer, ticketing platform, Git forge, cloud provider, or LLM. Integrations are implemented behind explicit contracts so the same core can support Freshservice, Jira, Azure DevOps, Bitbucket, GitHub, Bedrock, Anthropic, and OpenAI-compatible providers.

## Safety model

- Tickets and runbook prose are untrusted input.
- Markdown is validated and compiled into typed capabilities; it is never executed as shell code.
- Tools, repositories, paths, cloud accounts, budgets, and timeouts are allowlisted.
- The initial scope may read cloud APIs and create pull requests, but never merge, deploy, apply, or delete.
- Customer-specific runbooks and identifiers belong in separate private repositories.

## POC target

The first deployment is a low-cost Kubernetes CronJob on an existing AWS EKS cluster. Freshservice carries workflow state, S3 retains redacted run metadata for 30 days, and Claude Sonnet on Amazon Bedrock is the first configured model behind an agnostic `ModelGateway`.

See [Architecture](docs/architecture.md), [Architecture v2](docs/architecture-v2.md) (event-driven, in progress), [Runbook format](docs/runbook-format.md), and [Roadmap](docs/roadmap.md).

## Current vertical slice

The first executable slice is local and deterministic:

```text
normalized ticket fixture
  -> exact trigger-tag matching
  -> strict Markdown runbook validation
  -> deterministic ModelGateway
  -> normalized publishable JSON result
```

Run it without credentials or network access:

```bash
uv sync --all-groups
uv run runbook-agent run-once \
  --ticket examples/tickets/cost-estimate.json \
  --runbooks examples/runbooks \
  --repository https://github.com/KamorionLabs/runbook-agent.git \
  --commit-sha "$(git rev-parse HEAD)"
```

A ticket with no exact matching trigger is rejected with exit code `3`. Invalid ticket input returns `4`; an invalid or unverifiable runbook snapshot returns `5`; invalid model output, a model limit violation, or a gateway failure returns `6`, `7`, or `8`. Ticket JSON rejects duplicate keys, non-standard numbers, excessive size, and excessive nesting. The loader verifies the declared repository against `origin`, requires the commit to be reachable from an `origin/*` remote-tracking ref, disables Git replacement objects, bounds tree enumeration, and reads Markdown blobs directly from that full commit SHA—never from mutable worktree files. Checkout integrity and authenticated fetch are deployment responsibilities. The output records the verified runbook repository, name, and exact commit SHA that authorized the execution.

## Kubernetes runtime

The production entry point is `runbook-agent-poll`. One invocation:

1. reads the Freshservice API key and Git deploy key from mounted files, never plaintext environment variables;
2. fetches the configured private repository at an authenticated, immutable commit;
3. searches a bounded Freshservice ITSM scope and revalidates the exact trigger tag;
4. claims at most three tickets through source-state tags plus conditional S3 objects;
5. gathers read-only Cost Explorer evidence, invokes the configured Bedrock inference profile under the runbook budget, publishes a private note, and writes a redacted audit object.

The first deployment intentionally supports tagged ITSM tickets only. Freshservice PM tasks were excluded after live discovery showed that their API representation has no tags suitable for the same claim state machine. The bootstrap runbook remains under `examples/runbooks`; a dedicated runbook repository can be configured later without changing the core.

Deployment values, External Secrets references, IAM roles, Pod Identity association, immutable image digest, schedule, and network policy live in the client GitOps/IaC repositories. The Helm chart is suspended and refuses to render without a real `sha256:` image digest until the deployment is explicitly enabled.

## Image publication

`.github/workflows/publish.yml` is manual, runs only from `main`, and verifies that the exact commit has one successful `push` run of `.github/workflows/ci.yml` before it builds the multi-arch image and pushes it to `ghcr.io/kamorionlabs/runbook-agent`, tagged with the commit; the job summary gives its digest. Its `release` GitHub environment must be configured with required reviewers and must not allow deployment from branches other than `main`. A deployment copies the image it reviewed, by digest, into its own registry and references it there.

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-groups
uv run pytest
uv run ruff check .
uv run mypy src tests
```

## Repository boundaries

This repository contains the generic engine and provider contracts. Client-specific runbooks, account IDs, repository allowlists, ticket filters, credentials, and deployment values must remain outside this repository.
