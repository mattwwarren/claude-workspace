from cw.auto_dev_result.schema import is_known_blocker_reason
from cw.codex_review import _const


def test_codex_lane_blocker_constants_are_known() -> None:
    settings_and_labels = {
        "CODEX_REVIEWER_LABEL",
        "CODEX_FIX_LOOP_GROWTH_GUARD_KEY",
        "CODEX_FIX_LOOP_CUMULATIVE_GROWTH_BUDGET_KEY",
    }
    reasons = {
        value
        for name, value in vars(_const).items()
        if name.startswith("CODEX_")
        and name not in settings_and_labels
        and isinstance(value, str)
    }
    reasons.update(_const._CATEGORY_TO_REASON.values())
    reasons.add(_const.FIX_LOOP_DIVERGING)
    assert not {reason for reason in reasons if not is_known_blocker_reason(reason)}
