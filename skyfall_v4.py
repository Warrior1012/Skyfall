"""Guided command-line entry point for the Skyfall V4 local agent."""
from __future__ import annotations

import json

from config import DATA_DIR
from llm_provider import ProviderError
from orchestrator.app import V4AppError, build_v4_session
from orchestrator.contracts import ParamRef, RiskLevel
from orchestrator.locking import InstanceAlreadyRunning, SingleInstanceLock
from orchestrator.planner_llm import PlannerError
from orchestrator.policy import PolicyError
from orchestrator.skills.base import CancellationToken
from orchestrator.workspace import WorkspaceError


def _plain(value):
    if isinstance(value, ParamRef):
        return {"$ref": {"node": value.from_node, "output": value.output_name}}
    if isinstance(value, dict) or hasattr(value, "items"):
        return {str(key): _plain(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(child) for child in value]
    return value


def _print_proposal(proposal) -> None:
    plan = proposal.validated_plan
    print("\nProposed task:")
    print(f"  {plan.plan.objective}")
    print(f"  Plan ID: {proposal.plan_id}")
    for index, node in enumerate(plan.ordered_nodes, start=1):
        print(f"\n  {index}. {node.skill_name}  [node: {node.node_id}]")
        if node.depends_on:
            print("     Depends on: " + ", ".join(node.depends_on))
        print("     Parameters:")
        print(json.dumps(_plain(node.params), ensure_ascii=False, indent=6))
    print("\nRisk is computed by Skyfall immediately before each node.")
    print("The model cannot choose permissions or approve its own proposed actions.")


def _show_recovery(session) -> None:
    scan = session.scan_recovery()
    if scan.reclassified_interrupted or scan.reclassified_outcome_unknown:
        print(
            "\nRecovery scan: "
            f"{scan.reclassified_interrupted} node(s) marked interrupted, "
            f"{scan.reclassified_outcome_unknown} node(s) marked outcome_unknown."
        )
    for item in scan.plans:
        print(f"  Previous plan {item.plan_id}: {item.status}")
        if item.completed_nodes:
            print("    Completed: " + ", ".join(item.completed_nodes))
        if item.interrupted_nodes:
            print("    Interrupted: " + ", ".join(item.interrupted_nodes))
        if item.outcome_unknown_nodes:
            print("    Outcome unknown (never replayed): " + ", ".join(item.outcome_unknown_nodes))
        if item.reason:
            print("    " + item.reason)
    if scan.plans:
        print("  Nothing was resumed. Review old artifacts before starting a new task.\n")


def _approval_handler(session, token: CancellationToken):
    def approve(decision):
        print(f"\nApproval required: {decision.skill_name} / {decision.node_id}")
        print(f"  Computed risk: {decision.risk_level.name}")
        for reason in decision.reasons:
            print("  - " + reason)
        if decision.tainted_inputs:
            print("  Tainted inputs: " + ", ".join(decision.tainted_inputs))
        expected = "APPROVE" if decision.risk_level == RiskLevel.L3_EXPLICIT else "YES"
        print(f"  Type {expected} to authorize this single operation.")
        try:
            answer = input("  > ").strip().upper()
        except (KeyboardInterrupt, EOFError):
            token.cancel()
            return False
        if answer == "NO":
            return False
        if answer != expected:
            print("  Approval not granted.")
            return None
        return session.policy.record_human_approval(
            decision, confirmation_channel="typed", approved_by="console",
        )
    return approve


def main() -> int:
    print("Skyfall V4 | LOCAL-FIRST GUIDED MODE")
    print("Planner: local Ollama only | Cloud fallback: disabled")
    try:
        with SingleInstanceLock(DATA_DIR / "skyfall-v4.lock"):
            session = build_v4_session()
            print(f"Model: {session.config.ollama_model}")
            print(f"Privacy mode: {session.config.privacy_mode}")
            _show_recovery(session)

            while True:
                try:
                    objective = input("\nTask (or 'exit') > ").strip()
                except (KeyboardInterrupt, EOFError):
                    print("\nSkyfall V4 stopped.")
                    return 0
                if objective.casefold() in {"exit", "quit", "q"}:
                    return 0
                if not objective:
                    continue

                token = CancellationToken()
                try:
                    proposal = session.propose(objective, cancellation=token)
                    _print_proposal(proposal)
                    answer = input("\nType RUN to execute this plan, anything else to discard > ").strip()
                    if answer != "RUN":
                        print("Proposal discarded. No actions were executed.")
                        continue
                    result = session.execute(
                        proposal,
                        approval_handler=_approval_handler(session, token),
                        cancellation=token,
                    )
                    print(f"\nTask {result.status}: {result.plan_id}")
                    if result.completed_nodes:
                        print("Completed: " + ", ".join(result.completed_nodes))
                    if result.failed_node:
                        print("Stopped at node: " + result.failed_node)
                    if result.error_code:
                        print("Result code: " + result.error_code)
                    if result.status in {"interrupted", "failed"}:
                        print("Review the workspace and recovery report before retrying anything.")
                except (KeyboardInterrupt, EOFError):
                    token.cancel()
                    print("\nInput interrupted. The current plan was not automatically replayed.")
                except (ProviderError, PlannerError, V4AppError, PolicyError, WorkspaceError) as exc:
                    print(f"Task not started or safely stopped: {type(exc).__name__}: {exc}")
                except Exception as exc:
                    print(f"Task failed safely ({type(exc).__name__}).")

    except InstanceAlreadyRunning as exc:
        print(str(exc))
        return 2
    except KeyboardInterrupt:
        print("\nSkyfall V4 stopped.")
        return 0
    except Exception as exc:
        print(f"Skyfall V4 could not start ({type(exc).__name__}): {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
