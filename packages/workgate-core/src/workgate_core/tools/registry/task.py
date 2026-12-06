"""Durable semantic task MCP tool registry."""

from workgate_protocol.schemas.input_models.task import (
    OptionalTaskIdArg,
    PlanStepsArg,
    ProgressBlockersArg,
    ProgressFindingsArg,
    ProgressNextActionArg,
    ProgressSummaryArg,
    TaskActionArg,
    TaskIdArg,
    TaskLabelArg,
    TaskObjectiveArg,
)
from workgate_protocol.schemas.result_models.task import (
    TaskDeleteOutput,
    TaskOutput,
)

from ..declarative import DeclarativeToolRegistry


class TaskToolRegistry(DeclarativeToolRegistry):
    """Register semantic task lifecycle and plan tools."""

    name = "task"


task_tool = TaskToolRegistry.get_tool_decorator()


@task_tool(
    oauth_scopes=("shell:read", "shell:write"),
)
async def task(
    action: TaskActionArg,
    task_id: OptionalTaskIdArg = None,
    label: TaskLabelArg = None,
    objective: TaskObjectiveArg = None,
    summary: ProgressSummaryArg = None,
    findings: ProgressFindingsArg = None,
    next_action: ProgressNextActionArg = None,
    blockers: ProgressBlockersArg = None,
) -> TaskOutput | TaskDeleteOutput:
    """Create, inspect, report, transition, or delete one semantic task."""
    del (
        action,
        task_id,
        label,
        objective,
        summary,
        findings,
        next_action,
        blockers,
    )
    raise RuntimeError("task requires control routing")


@task_tool(
    oauth_scopes=("shell:read", "shell:write"),
)
async def task_plan(
    task_id: TaskIdArg,
    steps: PlanStepsArg,
) -> TaskOutput:
    """Replace one semantic task's complete plan."""
    del task_id, steps
    raise RuntimeError("task_plan requires control routing")
