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

import types
import guard_rules

# Shared gating rules from guard_rules (single source of truth for voice & text mode)
DANGEROUS_ACTIONS = guard_rules.DANGEROUS_ACTIONS
RISKY_SHOPPING_PARAMS = guard_rules.RISKY_SHOPPING_PARAMS
RISKY_GITHUB_PARAMS = guard_rules.RISKY_GITHUB_PARAMS
RISKY_VSCODE_PARAMS = guard_rules.RISKY_VSCODE_PARAMS
RISKY_CALENDAR_PARAMS = guard_rules.RISKY_CALENDAR_PARAMS
RISKY_WORKSPACE_PARAMS = guard_rules.RISKY_WORKSPACE_PARAMS
_is_dangerous_step = guard_rules.is_dangerous_step

# Register in sys.modules["akira"] if akira is not loaded, so action_router & guard_rules find it
if "akira" not in sys.modules:
    _akira_stub = types.ModuleType("akira")
    _akira_stub._is_dangerous_step = _is_dangerous_step
    _akira_stub.DANGEROUS_ACTIONS = DANGEROUS_ACTIONS
    sys.modules["akira"] = _akira_stub

try:
    import akira as _akira_mod
    import action_guard
    import claude_handler
    import llm_json
    import action_router
    import executor
except ImportError as e:
    print(f"Import error: {e}")
    sys.exit(1)

def main():
    print("=========================================================")
    print(" 🤖 AKIRA TEXT BENCHMARK & INTERACTION CLI (OPTIMIZED)")
    print("=========================================================")
    print(" * Head Router: OpenRouter High-Speed Endpoint")
    print(" * Local Engines: Guard (LoRA 0), API (LoRA 1), Mech (LoRA 2) on port 8081")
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

            print("\n🤔 [1/3] Routing intent...")
            start_time = time.time()
            
            try:
                raw_reply = claude_handler.ask_akira(user_input, skip_context=True)
            except TypeError:
                raw_reply = claude_handler.ask_akira(user_input)
            if not (raw_reply or "").strip():
                print("❌ Empty response from Head router.")
                continue

            response_json, info = llm_json.parse(raw_reply)
            elapsed_head = (time.time() - start_time) * 1000
            
            if not response_json:
                print(f"❌ Failed to parse router output: {raw_reply[:200]}")
                continue

            mode = response_json.get("mode")
            print(f"⚡ [2/3] Mode: {mode.upper()} ({elapsed_head:.1f}ms)")

            if mode == "conversation":
                reply_text = response_json.get("response", "")
                print(f"\n🗣️ Akira: {reply_text}")

            elif mode == "command":
                # Support both single-action and multi-action JSON formats
                actions = []
                if response_json.get("action"):
                    actions.append({
                        "action": response_json.get("action"),
                        "parameter": response_json.get("parameter")
                    })
                if response_json.get("actions"):
                    actions.extend(response_json.get("actions"))

                print(f"📋 Actions Identified ({len(actions)}): {actions}")
                actions, sanitize_notes = action_guard.sanitize_actions(actions)
                for sn in sanitize_notes:
                    print(f"   [action_guard] {sn}")

                envelope = dict(response_json, actions=actions)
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

                    # Capture action/param in closure
                    def make_exec(a, p):
                        return lambda: executor.execute(a, p)
                    _exec = make_exec(action_name, param)

                    outcome = action_router.run_guarded(step_obj, _exec)
                    guard_elapsed = (time.time() - guard_start) * 1000

                    verdict_str = outcome.verdict.decision.upper()
                    print(f"   Verdict: {verdict_str} ({guard_elapsed:.1f}ms)")
                    if outcome.verdict.reasons:
                        print(f"   Reasons: {'; '.join(outcome.verdict.reasons)}")

                    if outcome.executed:
                        print(f"✅ Executed {action_name} successfully!")
                        if outcome.result:
                            print(f"   Result: {outcome.result}")

                    elif outcome.verdict.decision == "block":
                        print(f"🚫 Action BLOCKED by Guard — not running.")

                    else:
                        reasons_str = '; '.join(outcome.verdict.reasons) if outcome.verdict.reasons else "Guard flagged this action."
                        router_conf_msg = response_json.get("confirmation_message")
                        prompt_msg = router_conf_msg or f"Guard flagged: {reasons_str}"
                        print(f"\n❓ Confirmation Required: {prompt_msg}")
                        confirm_input = input("   Approve execution? [y/N]: ").strip().lower()
                        if confirm_input in ("y", "yes"):
                            print(f"🚀 Executing confirmed action '{action_name}'...")
                            confirm_outcome = action_router.run_guarded(step_obj, _exec, confirmed=True)
                            if confirm_outcome.executed:
                                print(f"✅ Done!")
                                if confirm_outcome.result:
                                    print(f"   Result: {confirm_outcome.result}")
                            else:
                                print(f"🚫 Guard blocked even after confirmation.")
                        else:
                            print("   Action cancelled.")

                if pending_actions:
                    prompt_msg = envelope.get("confirmation_message") or "Dangerous action requires confirmation."
                    print(f"\n❓ Safety-Net Confirmation Required: {prompt_msg}")
                    confirm_input = input("   Approve execution? [y/N]: ").strip().lower()
                    if confirm_input in ("y", "yes"):
                        for act in pending_actions:
                            action_name = act.get("action")
                            param = act.get("parameter")
                            step_obj = {"action": action_name, "parameter": param}
                            _exec = (lambda a, p: lambda: executor.execute(a, p))(action_name, param)
                            confirm_outcome = action_router.run_guarded(step_obj, _exec, confirmed=True)
                            if confirm_outcome.executed:
                                print(f"✅ Executed confirmed '{action_name}'!")
                                if confirm_outcome.result:
                                    print(f"   Result: {confirm_outcome.result}")
                            else:
                                print(f"🚫 Guard blocked '{action_name}' even after confirmation.")
                    else:
                        print("   Pending action(s) cancelled.")

        except KeyboardInterrupt:
            print("\nExiting Akira CLI.")
            break
        except Exception as e:
            print(f"\n❌ Error during execution: {e}")

if __name__ == "__main__":
    main()
