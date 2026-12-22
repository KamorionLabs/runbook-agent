"""Code-defined capability registry used by runbook validation and dispatch."""

COST_ESTIMATE = "cloud.cost.estimate"
TICKET_HANDLE = "ticket.handle"
PULL_REQUEST_REVIEW = "pull_request.review"

SUPPORTED_CAPABILITIES = frozenset({COST_ESTIMATE, TICKET_HANDLE, PULL_REQUEST_REVIEW})

# Capabilities served by the v1 single-call processor; the others need the agent executor.
SINGLE_CALL_CAPABILITIES = frozenset({COST_ESTIMATE})

TOOLS_BY_CAPABILITY = {
    COST_ESTIMATE: frozenset({"aws.cost.read"}),
    TICKET_HANDLE: frozenset(
        {
            "ticket.read",
            "knowledge.read",
            "cloud.read",
            "kubernetes.read",
            "ticket.note.private",
            "ticket.status.set",
        }
    ),
    PULL_REQUEST_REVIEW: frozenset(
        {
            "pull_request.read",
            "pull_request.checks",
            "pull_request.discussion",
            "pull_request.file",
            "knowledge.read",
            "cloud.read",
            "kubernetes.read",
            "pull_request.comment",
            "pull_request.vote",
        }
    ),
}

# Tools that change something outside the agent. In proposal mode they are recorded, not run.
WRITE_TOOLS = frozenset(
    {"ticket.note.private", "ticket.status.set", "pull_request.comment", "pull_request.vote"}
)
