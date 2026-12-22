# Architecture

## Purpose

Runbook Agent converts ticket requests into bounded, reviewable outcomes. The generic core knows only provider-neutral contracts. Ticketing, model, Git, cloud, and runbook repositories are adapters.

## Initial POC

The first runtime is a Kubernetes CronJob in an existing AWS EKS cluster:

1. Read a private runbook repository at an immutable Git commit.
2. Poll eligible ticketing objects.
3. Claim one object using state carried by the ticketing platform.
4. Match and validate a runbook.
5. Ask a configured model adapter for structured output.
6. Apply deterministic allowlists and limits.
7. Produce a cost report or a pull request.
8. Publish the result to the ticket.
9. Store a redacted, compressed audit record for 30 days.

The POC deliberately has no database, queue, long-running API, or controller. A single CronJob with `concurrencyPolicy: Forbid` processes a small batch sequentially. If concurrency or delivery guarantees later require durable coordination, persistence can be introduced behind a port.

## Trust boundaries

- Ticket text and runbook prose are untrusted.
- Markdown is never executed as a command.
- Model output never grants permissions.
- Only typed, allowlisted tools are exposed.
- Git output stops at a pull request; merge and deployment are outside the agent.
- Client identifiers, credentials, allowlists, and runbooks live outside this repository.

## Provider boundaries

- `TicketingProvider`: Freshservice, Jira, or another work-management system.
- `ModelGateway`: Bedrock, Anthropic, OpenAI-compatible, or test mock.
- `GitProvider`: Azure DevOps, Bitbucket, or GitHub.
- `RunbookRepository`: a private Git repository pinned to a commit.

Claude Sonnet through Amazon Bedrock is the initial model configuration, not a domain dependency.

## Initial infrastructure profile

The first customer deployment targets an existing EKS tooling cluster in `eu-central-1`. It uses short-lived workload identity, read-only cloud roles, and a private object store with 30-day lifecycle for redacted audit records. These deployment choices do not enter the core contracts.
