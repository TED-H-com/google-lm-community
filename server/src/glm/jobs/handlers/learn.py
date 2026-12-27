"""Auto-discovered learning jobs; unsupported channel notifications stay queued."""

from glm.db.sql import transaction
from glm.dto import JsonObject
from glm.jobs.context import JobContext
from glm.jobs.errors import public_failure
from glm.jobs.registry import job_handler
from glm.learn import service, stages
from glm.learn.runtime import Runtime
from glm.learn.settings import Policy
from glm.store import jobs, learn


@job_handler("learn.run")
async def run(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn, transaction(conn):
        result = await learn.start_run(conn, ctx.job)
    return (
        {"run_id": result["id"], "state": result["state"]}
        if result
        else {"skipped": "another run is active or learning is disabled"}
    )


@job_handler("learn.accept")
async def accept(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn:
        policy = await learn.policy(conn)
    runtime = Runtime(ctx, policy)
    try:
        return await service.accept_candidate(runtime, payload["candidate_id"])
    except learn.BudgetExceeded as exc:
        async with runtime.write() as conn:
            await learn.accept_failed(conn, payload["candidate_id"], str(exc))
            if payload.get("run_id"):
                run = await learn.get(conn, "runs", payload["run_id"])
                await learn.set_report(conn, run["id"], {**run["report"], "budget": exc.resource})
        return {"budget": exc.resource}
    except jobs.LeaseLost:
        raise
    except Exception as exc:
        if ctx.job.attempts >= ctx.job.max_attempts:
            detail = public_failure(exc)
            async with runtime.write() as conn:
                await learn.accept_failed(conn, payload["candidate_id"], detail)
                if payload.get("run_id"):
                    run = await learn.get(conn, "runs", payload["run_id"])
                    report = run["report"]
                    report["errors"] = report.get("errors", []) + [
                        f"candidate {payload['candidate_id']}: {detail}"
                    ]
                    await learn.set_report(conn, run["id"], report)
        raise


@job_handler("learn.step")
async def step(ctx: JobContext, payload: JsonObject) -> JsonObject:
    async with ctx.connection() as conn:
        run = await learn.get(conn, "runs", payload["run_id"])
    if run["state"] != "running" or run["stage"] != payload["stage"]:
        return {"superseded": True}
    runtime = Runtime(ctx, Policy.model_validate(run["policy"]), run["id"])
    stage = learn.STAGES[run["stage"]]
    await ctx.progress({"stage": stage, "completed": run["stage"], "total": len(learn.STAGES)})
    update: JsonObject = {}
    feature = {"collect": "gaps", "resolve": "gaps"}.get(stage) or stage
    disabled = hasattr(runtime.policy, feature) and getattr(runtime.policy, feature) is False
    budget_skip = bool(run["report"].get("budget")) and stage not in {
        "settle",
        "resolve",
        "housekeeping",
        "digest",
    }
    try:
        if stage == "settle":
            async with runtime.write() as conn:
                pending = await learn.pending(conn, run["id"])
                poll = int(payload.get("poll", 0))
                if pending and poll < 60:
                    await learn.enqueue_stage(
                        conn, run["id"], run["stage"], delay=10, poll=poll + 1
                    )
                    return {"waiting": len(pending), "poll": poll + 1}
                update = {
                    "pending_ingestion": len(pending),
                    "errors": await learn.refresh_failures(conn, run["id"]),
                }
        elif budget_skip or (disabled and not (stage == "digest" and run["report"].get("budget"))):
            update = {"skipped": [stage]}
        else:
            update = await stages.execute_stage(runtime, run)
    except learn.BudgetExceeded as exc:
        update = {"budget": exc.resource, "skipped": [stage]}
    except jobs.LeaseLost:
        raise
    except Exception as exc:
        # Let the queue retry crashes; after the final attempt unblock future runs.
        if ctx.job.attempts >= ctx.job.max_attempts:
            async with runtime.write() as conn:
                await learn.fail_run(conn, run["id"], f"{stage}: {public_failure(exc)}"[:1000])
        raise
    async with runtime.write() as conn:
        current = await learn.get(conn, "runs", run["id"])
        if current["stage"] != run["stage"] or current["state"] != "running":
            return {"superseded": True}
        report = current["report"]
        for key, value in update.items():
            if key in {"errors", "skipped"}:
                report[key] = report.get(key, []) + value
            else:
                report[key] = value
        # Earlier item failures still matter when a later item exhausts the budget
        # before the stage can return its accumulated report.
        errors = report.get("errors", []) + await learn.checkpoint_errors(conn, runtime.owner)
        if errors:
            report["errors"] = list(dict.fromkeys(errors))
        report["usage"] = await learn.usage(conn)
        await learn.advance(conn, current, report)
    return {"stage": stage, **update}
