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


def _result_succeeded(res) -> bool:
    if isinstance(res, dict):
        if res.get("success") is False:
            return False
        if res.get("needs_confirmation") or res.get("needs_click_confirmation"):
            return False
        return bool(res.get("success", True))
    if isinstance(res, str):
        return not res.startswith(_akira_mod.FAILURE_PREFIXES)
    return res is not None


def _result_text(res) -> str:
    if isinstance(res, dict):
        return str(res.get("message") or res.get("confirm_message") or "")
    return str(res or "")


def _handle_executed(step_obj: dict, outcome, *, already_confirmed: bool = False) -> tuple[bool, str]:
    """Show a finished step. NEVER claim success unless the executor returned success.

    A self-gating action (move/organize/rename/sleep/force-kill/scripts...) returns
    needs_confirmation INSTEAD of acting. If already_confirmed=True (the user just
    approved this exact step in this turn), execute the closure right away so the
    user confirms ONCE instead of twice.
    """
    res = outcome.result
    if isinstance(res, dict) and callable(res.get("_execute")) and (
            res.get("needs_confirmation") or res.get("needs_click_confirmation")):
        if already_confirmed and res.get("needs_confirmation"):
            done = action_router.run_guarded(
                {"action": step_obj["action"], "parameter": step_obj.get("parameter")},
                res["_execute"], confirmed=True)
            if done.executed:
                ok = _result_succeeded(done.result)
                txt = _result_text(done.result) or ("Done." if ok else "Action did not succeed.")
                print(f"{'✅' if ok else '❌'} {txt}")
                return ok, txt
            msg = _akira_mod._guard_refusal_text(step_obj["action"], done)
            print(f"🚫 {msg}")
            return False, msg

        prompt = (res.get("confirm_message") or res.get("message")
                  or (f"Are you sure you want to click '{res.get('element_text')}'?"
                      if res.get("needs_click_confirmation") else _akira_mod._confirmation_prompt([step_obj])))
        print(f"\n❓ Confirmation Required: {prompt}")
        if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
            done = action_router.run_guarded(
                {"action": step_obj["action"], "parameter": step_obj.get("parameter")},
                res["_execute"], confirmed=True)
            if done.executed:
                ok = _result_succeeded(done.result)
                txt = _result_text(done.result) or ("Done." if ok else "Action did not succeed.")
                print(f"{'✅' if ok else '❌'} {txt}")
                return ok, txt
            msg = _akira_mod._guard_refusal_text(step_obj["action"], done)
            print(f"🚫 {msg}")
            return False, msg
        msg = "Action cancelled."
        print(f"   {msg}")
        return False, msg

    ok = _result_succeeded(res)
    txt = _result_text(res) or (f"Executed {step_obj['action']}." if ok else f"{step_obj['action']} failed.")
    if ok:
        print(f"✅ Executed {step_obj['action']}: {txt}")
    else:
        print(f"❌ {step_obj['action']} failed: {txt}")
    return ok, txt


def handle_utterance(user_input: str, session_id: str = "text_mode") -> dict:
    """One text turn through the SAME pipeline as the voice loop.

    Never prints optimistic 'Opening...' / 'Playing...' before execution succeeds.
    Records every turn into routing_pipeline so follow-ups ('more detailed',
    'not this') work identically in voice and text.
    """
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
        msg = "Failed to get a routing result."
        print(f"❌ {msg}")
        routing_pipeline.record_turn(session_id, user_input, msg)
        return {"mode": "error", "actions": [], "result": msg}

    mode = response_json.get("mode") or "conversation"
    print(f"⚡ [2/3] Mode: {str(mode).upper()} ({elapsed_head:.1f}ms)")

    if mode == "conversation":
        reply_text = response_json.get("response", "")
        print(f"\n🗣️ Akira: {reply_text}")
        routing_pipeline.record_turn(
            session_id, user_input, reply_text,
            private=bool(response_json.get("_private_reply")),
        )
        return {"mode": "conversation", "actions": [], "result": reply_text}
    if mode != "command":
        return {"mode": mode, "actions": [], "result": ""}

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

    safe_actions = envelope.get("actions") or []
    pending_actions = envelope.get("pending_actions") or []
    recorded_actions: list[dict] = []
    outcome_texts: list[str] = list(gated_notes)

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
        recorded_actions.append(step_obj)
        outcome = _run_step(step_obj)
        guard_elapsed = (time.time() - guard_start) * 1000

        print(f"   Verdict: {outcome.verdict.decision.upper()} ({guard_elapsed:.1f}ms)")
        if outcome.verdict.reasons:
            print(f"   Reasons: {'; '.join(outcome.verdict.reasons)}")

        if outcome.executed:
            _ok, txt = _handle_executed(step_obj, outcome)
            outcome_texts.append(txt)
        elif outcome.verdict.decision == "block":
            msg = _akira_mod._guard_refusal_text(action_name, outcome)
            print(f"🚫 {msg}")
            outcome_texts.append(msg)
        else:
            prompt_msg = _akira_mod._confirmation_prompt([step_obj])
            print(f"\n❓ Confirmation Required: {prompt_msg}")
            if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
                print(f"🚀 Executing confirmed action '{action_name}'...")
                confirm_outcome = _run_step(step_obj, confirmed=True)
                if confirm_outcome.executed:
                    _ok, txt = _handle_executed(step_obj, confirm_outcome)
                    outcome_texts.append(txt)
                else:
                    msg = "Guard blocked even after confirmation."
                    print(f"🚫 {msg}")
                    outcome_texts.append(msg)
            else:
                msg = f"Cancelled: {prompt_msg}"
                print("   Action cancelled.")
                outcome_texts.append(msg)

    if pending_actions:
        prompt_msg = envelope.get("confirmation_message") or _akira_mod._confirmation_prompt(pending_actions)
        print(f"\n❓ Safety-Net Confirmation Required: {prompt_msg}")
        if input("   Approve execution? [y/N]: ").strip().lower() in _YES:
            for act in pending_actions:
                step_obj = {"action": act.get("action"), "parameter": act.get("parameter")}
                recorded_actions.append(step_obj)
                confirm_outcome = _run_step(step_obj, confirmed=True)
                if confirm_outcome.executed:
                    _ok, txt = _handle_executed(step_obj, confirm_outcome, already_confirmed=True)
                    outcome_texts.append(txt)
                else:
                    msg = _akira_mod._guard_refusal_text(step_obj["action"], confirm_outcome)
                    print(f"🚫 {msg}")
                    outcome_texts.append(msg)
        else:
            for act in pending_actions:
                recorded_actions.append({"action": act.get("action"), "parameter": act.get("parameter")})
            msg = f"Cancelled ({prompt_msg})"
            print("   Pending action(s) cancelled.")
            outcome_texts.append(msg)

    final_text = " ".join(t for t in outcome_texts if t).strip()
    if final_text:
        print(f"\n🗣️ Akira: {final_text}")
    routing_pipeline.record_turn(
        session_id, user_input, final_text,
        actions=recorded_actions,
        private=bool(response_json.get("_private_reply")),
    )
    return {"mode": "command", "actions": recorded_actions, "result": final_text}


def main():
    print("=========================================================")
    print(" 🤖 AKIRA TEXT MODE (same routing pipeline as voice)")
    print("=========================================================")
    print(" * Routing: local rules -> Groq router -> Groq brain (Claude stays off unless enabled)")
    print(" * Safety: guard_rules + action_guard + guard_action_envelope + real confirmation")
    print(" Type your command and press Enter (or 'quit' to exit).\n")

    try:
        import local_server
        local_server.start_background()
    except Exception as _l8b_err:
        print(f" [local_8b] status=failed ({_l8b_err})")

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
