# Roadmap

## v2 — Event-driven bounded agent (in progress)

See [Architecture v2](architecture-v2.md). Slices: event contract and `pull_request` object type; runbook frontmatter v2; provider-agnostic agent executor behind `ModelGateway`; one-message entry point for a KEDA ScaledJob; Azure DevOps pull-request adapter; Helm chart with sandbox runtime class, network policy and agent gateway. Supersedes the CronJob deployment of Phase 1 and the per-ticket Jobs of Phase 3.

## Phase 0 — Contracts and deterministic core

- Provider-neutral ticket, runbook, model, and Git contracts.
- Exact trigger matching and typed execution plans.
- Deterministic policy guard for tools, repositories, paths, budgets, and timeouts.
- Mock adapters and contract tests.

## Phase 1 — First POC adapters

- Freshservice tickets and project tasks.
- Claude Sonnet through Amazon Bedrock.
- Azure DevOps pull requests.
- Bitbucket pull requests.
- Read-only AWS inventory, metrics, pricing, and cost data.
- Private Git runbook repository.
- Kubernetes CronJob deployment.

## Phase 2 — Reuse across contexts

- Jira adapter.
- GitHub pull-request adapter.
- Anthropic direct and OpenAI-compatible model adapters.
- Additional cloud inventory adapters.
- Configurable ticket filters, repository allowlists, and publication modes.

## Phase 3 — Scale only when justified

- Durable queue and persistence for concurrent processing.
- Per-ticket Kubernetes Jobs for stronger isolation.
- Richer policy engine when cloud-write capabilities are introduced.
- Multi-tenant control plane only if independent deployments become operationally expensive.

## Non-goals for the POC

- Automatic merge or deployment.
- Direct cloud mutation.
- General-purpose shell access for the model.
- Customer-specific logic in the generic engine.
- Database, queue, web API, or always-on worker without a demonstrated need.
