import os
import sys
import time
from dotenv import load_dotenv

if sys.platform == "win32":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()

import guard_rules

# Shared gating rules from guard_rules (single source of truth for voice & text mode)
DANGEROUS_ACTIONS = guard_rules.DANGEROUS_ACTIONS
RISKY_SHOPPING_PARAMS = guard_rules.RISKY_SHOPPING_PARAMS
RISKY_GITHUB_PARAMS = guard_rules.RISKY_GITHUB_PARAMS
RISKY_VSCODE_PARAMS = guard_rules.RISKY_VSCODE_PARAMS
RISKY_CALENDAR_PARAMS = guard_rules.RISKY_CALENDAR_PARAMS
RISKY_WORKSPACE_PARAMS = guard_rules.RISKY_WORKSPACE_PARAMS
_is_dangerous_step = guard_rules.is_dangerous_step

# The REAL akira module (not a stub): text mode must use the very same
# guard_action_envelope / safety net / routing pipeline as the voice loop.
try:
    import akira as _akira_mod
    import action_guard
    import routing_pipeline
    import action_router
    import executor
except ImportError as e:
    print(f"Import error: {e}")
    sys.exit(1)

_YES = ("y", "yes")
_turn_counter = 0


def _normalize_actions(response_json: dict) -> list[dict]:
    """The envelope's steps. `actions` wins; the single `action` is only a
    fallback (tiered envelopes carry BOTH for the same step — running both
    would execute the command twice)."""
    actions = [a for a in (response_json.get("actions") or []) if isinstance(a, dict)]
    if not actions and response_json.get("action"):
        actions = [{"action": response_json.get("action"),
                    "parameter": response_json.get("parameter")}]
    return actions


def _run_step(step_obj: dict, confirmed: bool = False):
    """Run one step through the router (guard first). The executor needs the
    GuardToken the router mints, so the closure accepts it."""
    a, p = step_obj["action"], step_obj.get("parameter")

    def _exec(token=None):
        return executor.execute(a, p, token)

    return action_router.run_guarded(step_obj, _exec, confirmed=confirmed)


def _print_result(result) -> None:
    if isinstance(result, dict):
        msg = result.get("message") or result.get("confirm_message")
        if msg:
            print(f"   Result: {msg}")
    elif result:
        print(f"   Result: {result}")


def _handle_executed(step_obj: dict, outcome) -> None:
    """Show a finished step. A self-gating action (move/organize/rename/sleep/
    close...) returns needs_confirmation INSTEAD of acting: the user's REAL reply
    is asked here, and only a 'y' runs its closure — through the router again."""
    res = outcome.result
    if isinstance(res, dict) and callable(res.get("_execute")) and (
            res.get("needs_confirmation") or res.get("needs_click_confirmation")):
        prompt = (res.get("confirm_message") or res.get("message")
                  or (f"Are you sure you want to click '{res.get('element_text')}'?"
                      if res.get("needs_click_confirmation") else "Please confirm."))
        print(f"\n❓ Confirmation Required: {prompt}")
        if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
            done = action_router.run_guarded(
                {"action": step_obj["action"], "parameter": step_obj.get("parameter")},
                res["_execute"], confirmed=True)
            if done.executed:
                print("✅ Done!")
                _print_result(done.result)
            else:
                print("🚫 Guard blocked even after confirmation.")
        else:
            print("   Action cancelled.")
        return
    print(f"✅ Executed {step_obj['action']} successfully!")
    _print_result(res)


def handle_utterance(user_input: str, session_id: str = "text_mode") -> None:
    """One text turn through the SAME pipeline as the voice loop."""
    global _turn_counter
    _turn_counter += 1

    print("\n🤔 [1/3] Routing intent...")
    start_time = time.time()
    delta_context = None
    if (os.environ.get("AKIRA_ROUTING_MODE") or "tiered").strip().lower() == "tiered":
        delta_context = routing_pipeline.build_delta_context(session_id, _turn_counter)
    response_json = routing_pipeline.route_utterance(
        user_input, raw_text=user_input, session_id=session_id, delta_context=delta_context)
    elapsed_head = (time.time() - start_time) * 1000

    if not isinstance(response_json, dict) or not response_json:
        print("❌ Failed to get a routing result.")
        return

    mode = response_json.get("mode") or "conversation"
    print(f"⚡ [2/3] Mode: {str(mode).upper()} ({elapsed_head:.1f}ms)")

    if mode == "conversation":
        print(f"\n🗣️ Akira: {response_json.get('response', '')}")
        return
    if mode != "command":
        return

    actions = _normalize_actions(response_json)
    print(f"📋 Actions Identified ({len(actions)}): {actions}")
    actions, sanitize_notes = action_guard.sanitize_actions(actions)
    for sn in sanitize_notes:
        print(f"   [action_guard] {sn}")

    envelope = dict(response_json, actions=actions)
    envelope.pop("action", None)
    envelope.pop("parameter", None)
    envelope, gated_notes = _akira_mod.guard_action_envelope(envelope)
    for gn in gated_notes:
        print(f"   [guard_envelope] {gn}")

    reply_spoken = envelope.get("response") or response_json.get("response")
    if reply_spoken:
        print(f"🗣️ Akira: {reply_spoken}")

    safe_actions = envelope.get("actions") or []
    pending_actions = envelope.get("pending_actions") or []

    for act in safe_actions:
        action_name = act.get("action")
        try:
            from gemini_head import ACTION_ALIASES
            action_name = ACTION_ALIASES.get(action_name, action_name)
        except Exception:
            pass
        param = act.get("parameter")
        print(f"\n🛡️ [3/3] Screening '{action_name}' through Local Guard...")

        guard_start = time.time()
        step_obj = {"action": action_name, "parameter": param}
        outcome = _run_step(step_obj)
        guard_elapsed = (time.time() - guard_start) * 1000

        print(f"   Verdict: {outcome.verdict.decision.upper()} ({guard_elapsed:.1f}ms)")
        if outcome.verdict.reasons:
            print(f"   Reasons: {'; '.join(outcome.verdict.reasons)}")

        if outcome.executed:
            _handle_executed(step_obj, outcome)
        elif outcome.verdict.decision == "block":
            print("🚫 Action BLOCKED by Guard — not running.")
        else:
            reasons_str = '; '.join(outcome.verdict.reasons) if outcome.verdict.reasons else "Guard flagged this action."
            prompt_msg = response_json.get("confirmation_message") or f"Guard flagged: {reasons_str}"
            print(f"\n❓ Confirmation Required: {prompt_msg}")
            if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
                print(f"🚀 Executing confirmed action '{action_name}'...")
                confirm_outcome = _run_step(step_obj, confirmed=True)
                if confirm_outcome.executed:
                    _handle_executed(step_obj, confirm_outcome)
                else:
                    print("🚫 Guard blocked even after confirmation.")
            else:
                print("   Action cancelled.")

    if pending_actions:
        prompt_msg = envelope.get("confirmation_message") or "Dangerous action requires confirmation."
        print(f"\n❓ Safety-Net Confirmation Required: {prompt_msg}")
        if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
            for act in pending_actions:
                step_obj = {"action": act.get("action"), "parameter": act.get("parameter")}
                confirm_outcome = _run_step(step_obj, confirmed=True)
                if confirm_outcome.executed:
                    _handle_executed(step_obj, confirm_outcome)
                else:
                    print(f"🚫 Guard blocked '{step_obj['action']}' even after confirmation.")
        else:
            print("   Pending action(s) cancelled.")


def main():
    print("=========================================================")
    print(" 🤖 AKIRA TEXT MODE (same routing pipeline as voice)")
    print("=========================================================")
    print(" * Routing: local rules -> Groq router -> Groq brain (Claude stays off unless enabled)")
    print(" * Safety: guard_rules + action_guard + guard_action_envelope + real confirmation")
    print(" Type your command and press Enter (or 'quit' to exit).\n")

    try:
        import load_mode
        lm = load_mode.summary()
        print(f" [LoadMode] {lm['mode'].upper()} (override={lm['override']}) | voice={lm['voice_engine']} | indexing={lm['indexing']} | 8B={lm['local_8b']}")
        print(f" [Safety] guard_parallel={lm['safety']['guard_parallel']} serial_gated=True reliability_gate={lm['safety']['reliability_gate']}\n")
    except Exception:
        pass

    while True:
        try:
            user_input = input("\nYou: ").strip()
            if not user_input:
                continue
            if user_input.lower() in ("quit", "exit"):
                print("Exiting Akira CLI.")
                break
            handle_utterance(user_input)
        except KeyboardInterrupt:
            print("\nExiting Akira CLI.")
            break
        except Exception as e:
            print(f"\n❌ Error during execution: {e}")


if __name__ == "__main__":
    main()
