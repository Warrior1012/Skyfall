"""Guided command-line entry point for the Skyfall V4 local agent."""
from __future__ import annotations

import atexit
import json
import logging
from importlib.util import find_spec
from pathlib import Path

from config import DATA_DIR, load_config
from orchestrator.first_run import run_first_run_checks
from orchestrator.logging_setup import configure_logging
from llm_provider import ProviderError
from orchestrator.app import V4AppError, build_v4_session
from orchestrator.action_contract import ExecutionMode
from orchestrator.contracts import ParamRef, RiskLevel
from orchestrator.windows_host import VisibleStopControl, WindowsHostError, build_windows_hybrid_runtime
from orchestrator.locking import InstanceAlreadyRunning, SingleInstanceLock
from orchestrator.memory import MemoryStore, MemoryStoreError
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


def _print_artifacts(session, plan_id: str) -> None:
    """Show only registered artifacts that still resolve inside this task workspace."""
    try:
        registered = session.state_store.list_artifacts(plan_id)
    except Exception as exc:
        print(f"\\nWorkspace artifact listing unavailable ({type(exc).__name__}).")
        return
    if not registered:
        return
    try:
        workspace_root = Path(session.workspace_root).expanduser().resolve()
        plan_root = (workspace_root / plan_id).resolve()
        plan_root.relative_to(workspace_root)
    except (OSError, RuntimeError, ValueError, TypeError):
        print("\\nWorkspace artifact root could not be resolved safely.")
        return

    printed = 0
    print("\\nRegistered workspace artifacts (local files):")
    for record in registered:
        relative = record.get("relative_path") if isinstance(record, dict) else None
        if not isinstance(relative, str) or not relative:
            continue
        try:
            path = (plan_root / relative).resolve(strict=True)
            path.relative_to(plan_root)
            if not path.is_file():
                continue
            size = record.get("size_bytes")
            if type(size) is int and size >= 0:
                print(f"  {path} ({size:,} bytes)")
            else:
                print(f"  {path}")
            printed += 1
        except (OSError, RuntimeError, ValueError):
            # A missing, escaped or replaced artifact is not exposed to the user.
            continue
    if printed == 0:
        print("  No currently accessible registered artifact paths.")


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



class VoiceCommandError(RuntimeError):
    """A one-shot local voice transcription could not safely become a task."""


def _capture_voice_objective(*, confirmed: bool, listen=None, preflight=None):
    """Capture one explicitly opted-in utterance; never handles approvals or actions."""
    if confirmed is not True:
        return None
    if preflight is None:
        required = ("sounddevice", "torch", "silero_vad", "faster_whisper")
        missing = []
        for name in required:
            try:
                available = find_spec(name) is not None
            except (ImportError, ValueError):
                available = False
            if not available:
                missing.append(name)
        if missing:
            raise VoiceCommandError(
                "Optional voice packages are missing: " + ", ".join(missing)
                + ". Install them with: python -m pip install -r requirements-voice.txt"
            )
    else:
        try:
            preflight()
        except VoiceCommandError:
            raise
        except Exception as exc:
            detail = str(exc).strip()
            if detail and ("missing" in detail.casefold() or "install" in detail.casefold()):
                raise VoiceCommandError(detail[:300]) from None
            raise VoiceCommandError(
                f"Optional voice preflight failed ({type(exc).__name__})."
            ) from None
    if listen is None:
        try:
            from voice_input import listen_detailed
        except Exception as exc:
            raise VoiceCommandError(
                "Local voice input could not be loaded. Install requirements-voice.txt."
            ) from exc
        listen = listen_detailed
    try:
        transcript = listen(max_seconds=15.0, silence_seconds=1.0)
    except Exception as exc:
        message = str(exc)
        if "missing" in message.casefold() or "install" in message.casefold():
            raise VoiceCommandError(message) from None
        raise VoiceCommandError(f"One-shot voice capture failed ({type(exc).__name__}).") from None
    text_value = getattr(transcript, "text", None)
    confidence = getattr(transcript, "confidence", None)
    if not isinstance(text_value, str) or not text_value.strip():
        raise VoiceCommandError("No usable words were transcribed; no task was created.")
    text_value = " ".join(text_value.split())
    if len(text_value) > 500:
        raise VoiceCommandError("Voice transcript exceeds the 500-character task limit; no task was created.")
    if type(confidence) not in (int, float) or not 0.45 <= float(confidence) <= 1.0:
        raise VoiceCommandError("Speech confidence is too low or unavailable; transcript discarded. Type the task instead.")
    return text_value, float(confidence)

def _run_hybrid_task(session, objective: str) -> None:
    """Run the opt-in one-step Windows UIA hybrid loop for one task."""
    if not objective.strip() or len(objective) > 500:
        print("Hybrid objective must contain 1–500 characters.")
        return
    print("\\nHybrid UIA task: " + objective)
    print("Only UI Automation control metadata is sent to local Ollama; screenshots are not sent to the planner.")
    mode_answer = input("Type LIVE to permit one-step Windows actions; anything else selects DRY_RUN > ").strip()
    mode = ExecutionMode.LIVE if mode_answer == "LIVE" else ExecutionMode.DRY_RUN

    def preview(proposal):
        print("\\nUIA proposal:")
        print(f"  Action: {proposal.action_type}")
        print(f"  Target: {proposal.target_label}")
        print(f"  Control window: {proposal.window.process_name} (PID {proposal.window.pid})")
        print(f"  Computed risk: {proposal.risk_level.name}")
        if proposal.action_type == "type_text":
            try:
                preview_value = runtime.secret_vault.peek(proposal.params.get("secret_ref", ""))
            except Exception:
                preview_value = "[unavailable; action will be blocked]"
            print("  Exact text to enter: " + repr(preview_value))
        print("  The proposal expires with its current UIA evidence.")

    def approve(proposal, observation):
        expected = "APPROVE" if proposal.risk_level == RiskLevel.L3_EXPLICIT else "YES"
        print("\\nHuman approval required for exactly one action.")
        print(f"  Type {expected} to authorize this action; NO denies it; any other input defers approval.")
        answer = input("  > ").strip().upper()
        if answer != expected:
            if answer == "NO":
                return runtime.approvals.record_decision(
                    proposal.proposal_id, approved=False, channel="typed",
                    current_observation=observation, reason="user_denied",
                )
            return None
        return runtime.approvals.record_decision(
            proposal.proposal_id, approved=True, channel="typed",
            current_observation=observation, reason="console_typed_approval",
        )

    def verify_completion(task, observation, prior_results):
        print("\\nThe local planner proposed no further action.")
        print("Inspect the target application yourself before confirming completion.")
        return input("Type DONE only if the requested outcome is visibly complete > ").strip() == "DONE"

    runtime = build_windows_hybrid_runtime(
        session,
        objective=objective,
        mode=mode,
        approval_prompter=approve,
        completion_verifier=verify_completion,
        proposal_preview=preview,
    )
    stop_window = None
    if mode == ExecutionMode.LIVE:
        print("\\nLIVE mode: use the visible STOP SKYFALL window, double-tap Esc, or Ctrl+Alt+Esc to cancel.")
        print("Ctrl+C also stops the CLI. Physical input during a dispatched action takes control away.")
        print("Keep the target app visible and do not use a window containing secrets.")
        if not runtime.start_windows_controls():
            runtime.stop_windows_controls()
            print("LIVE refused: native keyboard/mouse takeover hooks could not be installed.")
            return
        stop_window = VisibleStopControl(runtime.controller)
        if not stop_window.start():
            stop_window.stop()
            runtime.stop_windows_controls()
            print("LIVE refused: the visible STOP SKYFALL window could not be created.")
            return
    try:
        result = runtime.loop.run()
        if session.record_hybrid_learning_outcome(result, execution_mode=mode):
            print("Host-confirmed completion stored in local SLE metadata.")
        print(f"\\nHybrid task status: {result.status}")
        print(f"Steps: {result.steps}; dispatches: {result.metrics.dispatched}; replans: {result.metrics.replans}")
        if result.error_code:
            print("Result code: " + result.error_code)
        if result.pending_proposal_id:
            print("Pending approval proposal: " + result.pending_proposal_id)
        if result.status == "outcome_unknown":
            print("The action may have run. Inspect the application before taking any further action; Skyfall did not retry.")
    finally:
        if stop_window is not None:
            stop_window.stop()
        runtime.stop_windows_controls()


def _handle_memory_command(memory, line: str) -> bool:
    """Handle explicit local-memory commands without involving the planner."""
    if not line.startswith(":"):
        return False
    command, _, argument = line.partition(" ")
    argument = argument.strip()
    if command not in {":memory", ":remember", ":recall", ":forget", ":help"}:
        return False

    if command == ":help":
        print("Commands: :voice, :hybrid <task>, :learn [status|on|off|episodes [task-kind]|reflect|feedback|facts|fact-add|verify|forget|skill|skills|approve|retire|erase], :memory [on|off], :remember <text>, :recall <query>, :forget <id|all>")
        return True
    if memory is None:
        print("Local memory is unavailable on this SQLite build; no notes were stored.")
        return True

    try:
        if command == ":memory":
            if argument == "on":
                print("Notes are stored as plain text in a local SQLite file and are not encrypted.")
                confirmation = input("Type ENABLE MEMORY to opt in > ").strip()
                memory.set_enabled(True, confirmation=confirmation)
                print("Local memory enabled. Nothing will be captured automatically.")
            elif argument == "off":
                confirmation = input("Type DISABLE MEMORY to pause memory > ").strip()
                memory.set_enabled(False, confirmation=confirmation)
                print("Local memory disabled. Existing notes are retained.")
            elif not argument:
                print("Local memory: " + ("enabled" if memory.enabled else "disabled"))
            else:
                print("Usage: :memory [on|off]")
            return True

        if command == ":remember":
            if not argument:
                print("Usage: :remember <text you explicitly want to save>")
                return True
            confirmation = input("Type SAVE MEMORY to store this note locally > ").strip()
            if confirmation != "SAVE MEMORY":
                print("Note discarded.")
                return True
            note_id = memory.remember(argument)
            print(f"Saved local note #{note_id}. It will not be sent to the planner.")
            return True

        if command == ":recall":
            if not argument:
                print("Usage: :recall <search words>")
                return True
            results = memory.search(argument)
            if not results:
                print("No matching saved notes.")
            else:
                for note in results:
                    print(f"  #{note.note_id} [{note.created_at}] {note.snippet}")
            return True

        if command == ":forget":
            if argument.casefold() == "all":
                confirmation = input("Type DELETE ALL MEMORY to erase every saved note > ").strip()
                removed = memory.clear(confirmation=confirmation)
                print(f"Deleted {removed} local note(s).")
            else:
                try:
                    note_id = int(argument)
                except ValueError:
                    print("Usage: :forget <note-id|all>")
                    return True
                confirmation = input(f"Type DELETE MEMORY {note_id} to remove that note > ").strip()
                if confirmation != f"DELETE MEMORY {note_id}":
                    print("Deletion cancelled.")
                    return True
                print("Note deleted." if memory.forget(note_id) else "No note with that ID.")
            return True
    except (MemoryStoreError, ValueError) as exc:
        print(f"Memory command not completed: {type(exc).__name__}: {exc}")
        return True
    return False


def _handle_sle_command(session, line: str) -> bool:
    """Expose explicit SLE consent, recall, reflection and erase controls."""
    if not line.startswith(":learn"):
        return False
    command, _, argument = line.partition(" ")
    argument = argument.strip()
    try:
        if not argument or argument == "status":
            stats = session.learning.get_stats()
            print("Skyfall Learning Engine: " + ("enabled" if stats["enabled"] else "disabled"))
            print(
                f"Stored memory: {stats['episodes']}/{stats['episode_limit']} episodes, "
                f"{stats['facts']}/{stats['fact_limit']} facts, "
                f"{stats['skills']}/{stats['skill_limit']} skill candidates."
            )
            print("Planner memory recall: " + ("enabled" if stats["enabled"] else "paused"))
            print("SLE stores bounded local text metadata only; it does not capture screenshots, raw OCR, audio or transcripts.")
            return True
        if argument == "on":
            print("Enabling SLE allows bounded task outcome summaries to be stored locally in the existing V4 SQLite database.")
            confirmation = input("Type ENABLE SKYFALL LEARNING to opt in > ").strip()
            session.set_learning_enabled(True, confirmation=confirmation)
            print("SLE enabled. No historical tasks will be imported.")
            return True
        if argument == "off":
            confirmation = input("Type DISABLE SKYFALL LEARNING to pause learning > ").strip()
            session.set_learning_enabled(False, confirmation=confirmation)
            print("SLE disabled. Existing learning data is retained.")
            return True
        if argument.startswith("episodes"):
            task_kind = argument.partition(" ")[2].strip() or None
            episodes = session.search_learning(task_kind=task_kind, limit=20)
            if not episodes:
                print("No stored SLE episodes.")
            for item in episodes:
                print(
                    f"  {item.episode_id} | {item.outcome} | {item.task_kind} "
                    f"| source={item.provenance} | {item.summary}"
                )
            return True
        if argument.startswith("reflect "):
            episode_id = argument.partition(" ")[2].strip()
            result = session.reflect_learning_episode(episode_id)
            print("Local reflection completed. Outputs are unverified drafts only.")
            print("Facts created: " + str(len(result["fact_ids"])))
            if result["skill_id"]:
                print("Skill draft: " + result["skill_id"])
            return True
        if argument.startswith("facts "):
            query = argument.partition(" ")[2].strip()
            facts = session.learning.search_facts(query=query, limit=20)
            for fact in facts:
                print(f"  {fact.fact_id} | [{fact.confidence:.2f}] verified={fact.verified} | {fact.subject} {fact.predicate} {fact.object_text}")
            if not facts:
                print("No matching SLE facts.")
            return True
        if argument == "fact-add":
            if not session.learning.enabled:
                print("SLE is paused. Enable learning before adding a fact.")
                return True
            print("Add a local fact. It will remain unverified until you review it.")
            subject = input("Subject > ").strip()
            predicate = input("Predicate > ").strip()
            object_text = input("Fact / value > ").strip()
            fact_id = session.learning.add_fact(
                subject=subject, predicate=predicate, object_text=object_text,
                confidence=0.5, provenance="user_manual",
            )
            print(f"Unverified fact added: {fact_id}")
            print(f"Review it with :learn facts {subject}")
            print(f"Verify it with :learn verify {fact_id}")
            return True
        if argument.startswith("feedback "):
            _, _, details = argument.partition(" ")
            episode_id, _, rating_text = details.partition(" ")
            rating_map = {"unhelpful": -1, "neutral": 0, "helpful": 1}
            rating = rating_map.get(rating_text.strip().casefold())
            if not episode_id or rating is None:
                print("Usage: :learn feedback <episode-id> <helpful|neutral|unhelpful>")
                return True
            feedback = session.learning.record_feedback(episode_id, rating=rating)
            print(f"Saved {rating_text.strip().casefold()} feedback for episode {feedback.episode_id}.")
            return True
        if argument.startswith("verify "):
            if not session.learning.enabled:
                print("SLE is paused. Enable learning before verifying a fact.")
                return True
            fact_id = argument.partition(" ")[2].strip()
            fact = session.learning.get_fact(fact_id)
            if fact is None:
                print("No matching SLE fact.")
                return True
            print("Exact fact content to be verified:")
            print(json.dumps({
                "fact_id": fact.fact_id,
                "subject": fact.subject,
                "predicate": fact.predicate,
                "object_text": fact.object_text,
                "confidence": fact.confidence,
                "provenance": fact.provenance,
            }, ensure_ascii=False, indent=2))
            confirmation_phrase = f"VERIFY SKYFALL FACT {fact_id}"
            print(f"After reviewing the displayed fact. Type exactly: {confirmation_phrase}")
            confirmation = input("> ").strip()
            digest = session.learning.verify_fact(
                fact_id, expected_fact=fact, confirmation=confirmation
            )
            print("Fact marked as user-verified.")
            print(f"Verified fact content SHA-256: {digest}")
            return True
        if argument.startswith("forget "):
            _, _, details = argument.partition(" ")
            kind, _, item_id = details.partition(" ")
            item_id = item_id.strip()
            if kind == "episode" and item_id:
                confirmation = input(f"Type FORGET SKYFALL EPISODE {item_id} to delete it > ").strip()
                removed = session.learning.forget_episode(item_id, confirmation=confirmation)
            elif kind == "fact" and item_id:
                confirmation = input(f"Type FORGET SKYFALL FACT {item_id} to delete it > ").strip()
                removed = session.learning.forget_fact(item_id, confirmation=confirmation)
            elif kind == "skill" and item_id:
                confirmation = input(f"Type FORGET SKYFALL SKILL {item_id} to delete it > ").strip()
                removed = session.learning.forget_skill(item_id, confirmation=confirmation)
            else:
                print("Usage: :learn forget <episode|fact|skill> <id>")
                return True
            print("SLE record deleted." if removed else "No matching SLE record.")
            return True
        if argument.startswith("skill "):
            skill_id = argument.partition(" ")[2].strip()
            skill = session.learning.get_skill(skill_id)
            if skill is None:
                print("No matching SLE skill.")
                return True
            print(f"Skill: {skill.name} v{skill.version} | lifecycle={skill.status}")
            print(f"ID: {skill.skill_id}")
            print(f"Confidence: {skill.confidence:.2f} | provenance={skill.provenance}")
            if skill.approved_by == "user" and skill.approved_at and skill.approved_spec_digest:
                print(
                    "Planner recall approval: user-approved advisory hint only "
                    f"(registry={skill.registry_digest}, at={skill.approved_at})."
                )
            else:
                print("Planner recall approval: not approved.")
            print("Specification (descriptive metadata only):")
            print(json.dumps(skill.specification, ensure_ascii=False, indent=2))
            print("This record is not executable and is not registered in the skill runtime.")
            return True
        if argument.startswith("approve "):
            if not session.learning.enabled:
                print("SLE is paused. Enable learning before approving a skill for planner recall.")
                return True
            skill_id = argument.partition(" ")[2].strip()
            candidate = session.learning.get_skill(skill_id)
            if candidate is None:
                print("No matching SLE skill candidate.")
                return True
            if candidate.status not in {"draft", "validated"}:
                print("Only a draft/validated candidate can be approved for advisory recall.")
                return True
            print(f"Candidate: {candidate.name} v{candidate.version} | lifecycle={candidate.status}")
            print(f"Registry binding: {candidate.registry_digest}")
            print("Exact procedure specification to be approved:")
            print(json.dumps(candidate.specification, ensure_ascii=False, indent=2))
            print("This approves advisory planner context only. It does not make the procedure executable or register it.")
            approval_phrase = f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}"
            print(f"After reviewing the displayed specification. Type exactly: {approval_phrase}")
            confirmation = input("> ").strip()
            session.learning.approve_skill_for_recall(
                skill_id,
                expected_specification=candidate.specification,
                confirmation=confirmation,
            )
            approved = session.learning.get_skill(skill_id)
            print("Skill approved for advisory planner recall only. It remains non-executable and is not registered.")
            if approved is not None and approved.approved_at and approved.approved_spec_digest:
                print(
                    "Planner recall approval: user-approved advisory hint only "
                    f"(registry={approved.registry_digest}, content_sha256={approved.approved_spec_digest})."
                )
            return True
        if argument.startswith("retire "):
            if not session.learning.enabled:
                print("SLE is paused. Enable learning before retiring a skill.")
                return True
            skill_id = argument.partition(" ")[2].strip()
            confirmation = input(f"Type RETIRE SKYFALL SKILL {skill_id} to retire it > ").strip()
            session.learning.retire_skill(skill_id, confirmation=confirmation)
            print("Skill retired. It remains non-executable metadata.")
            return True
        if argument.startswith("skills"):
            _, _, status = argument.partition(" ")
            skills = session.learning.list_skills(status=status.strip() or None, limit=30)
            for skill in skills:
                print(f"  {skill.skill_id} | {skill.status} | {skill.name} v{skill.version} | confidence={skill.confidence:.2f}")
            if not skills:
                print("No matching SLE skills.")
            return True
        if argument == "erase":
            confirmation = input("Type ERASE SKYFALL LEARNING to delete all SLE episodes, facts and skills > ").strip()
            session.learning.erase_all(confirmation=confirmation)
            print("SLE data erased and learning disabled.")
            return True
        print("Usage: :learn [status|on|off|episodes [task-kind]|reflect <episode-id>|facts <query>|fact-add|feedback <episode-id> <helpful|neutral|unhelpful>|verify <fact-id>|forget <episode|fact|skill> <id>|skills [status]|approve <skill-id>|retire <skill-id>|erase]")
        return True
    except Exception as exc:
        print(f"SLE command not completed: {type(exc).__name__}: {exc}")
        return True


def main() -> int:
    try:
        config = load_config()
        report = run_first_run_checks(config=config)
        if report.ok:
            configure_logging(DATA_DIR)
            logging.getLogger("skyfall.runtime").info(
                "V4 CLI startup checks passed; privacy_mode=%s model=%s",
                config.privacy_mode, config.ollama_model,
            )
    except Exception as exc:
        print(f"Skyfall preflight failed safely ({type(exc).__name__}).")
        return 1

    print("Skyfall V4 | LOCAL-FIRST GUIDED MODE")
    print("Planner: local Ollama only | Cloud fallback: disabled")
    print(report.render())
    if not report.ok:
        print("Startup blocked: resolve the failed local checks before continuing.")
        return 1

    try:
        with SingleInstanceLock(DATA_DIR / "skyfall-v4.lock"):
            session = build_v4_session(config=config)
            atexit.register(session.close)
            logging.getLogger("skyfall.runtime").info("V4 CLI session created")
            try:
                memory = MemoryStore(DATA_DIR / "v4_memory.sqlite3")
            except MemoryStoreError as exc:
                memory = None
                print(f"Local memory unavailable: {exc}")
            print(f"Model: {session.config.ollama_model}")
            print(f"Privacy mode: {session.config.privacy_mode}")
            print("Explicit local memory: " + ("enabled" if memory is not None and memory.enabled else "disabled"))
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
                if objective.casefold() == ":voice":
                    print("\nVoice mode records one utterance locally. Audio is discarded after transcription.")
                    print("Do not dictate passwords, OTPs, payment details or other secrets.")
                    try:
                        consent = input("Type START VOICE to open the microphone once > ").strip()
                        captured = _capture_voice_objective(confirmed=(consent == "START VOICE"))
                        if captured is None:
                            print("Voice capture cancelled; microphone was not opened.")
                            continue
                        objective, confidence = captured
                        print(f"Transcript ({confidence:.2f} confidence): {objective}")
                        print("This transcript is only a task proposal. RUN and every approval still require typing.")
                    except (VoiceCommandError, KeyboardInterrupt, EOFError) as exc:
                        if isinstance(exc, (KeyboardInterrupt, EOFError)):
                            print("Voice capture cancelled.")
                        else:
                            print(f"Voice task not created: {exc}")
                        continue
                if objective.startswith(":hybrid"):
                    _, _, hybrid_objective = objective.partition(" ")
                    if not hybrid_objective.strip():
                        print("Usage: :hybrid <task objective>")
                        continue
                    try:
                        _run_hybrid_task(session, hybrid_objective.strip())
                    except (KeyboardInterrupt, EOFError):
                        print("\\nHybrid task interrupted. Any uncertain action must be inspected before resuming.")
                    except (WindowsHostError, ProviderError, PlannerError, V4AppError) as exc:
                        print(f"Hybrid task not started or safely stopped: {type(exc).__name__}: {exc}")
                    except Exception as exc:
                        print(f"Hybrid task failed safely ({type(exc).__name__}).")
                    continue
                if _handle_sle_command(session, objective):
                    continue
                if _handle_memory_command(memory, objective):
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
                    _print_artifacts(session, result.plan_id)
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
