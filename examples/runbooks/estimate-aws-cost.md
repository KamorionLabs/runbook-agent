---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types:
  - itsm_ticket
allowed_tools:
  - aws.cost.read
limits:
  max_cost_usd: 0.25
  timeout_seconds: 60
---
# Estimate AWS cost

Produce a sourced monthly cost estimate from read-only evidence.

Return assumptions, sources, and limitations. Never mutate cloud resources, merge a pull request, apply infrastructure changes, deploy, or modify permissions.
