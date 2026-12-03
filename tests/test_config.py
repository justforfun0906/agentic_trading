from harness.config import settings


def test_required_keys_in_their_sections():
    s = settings()
    h = s["harness"]
    for k in ("max_delegation_depth", "tool_result_max_chars", "concurrency", "auto_commit_tools", "sandbox"):
        assert k in h, f"harness.{k} missing (a block pasted into the middle of the section?)"
    assert set(s["memory"]) == {"context_chars", "loop_budget_chars", "keep_recent_tool_results",
                                "inject_chars", "max_lessons_per_run"}
