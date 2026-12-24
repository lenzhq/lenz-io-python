"""Tests for MathFindingDetail and VisualFindingDetail on Finding."""

from __future__ import annotations

from lenz_io import Finding, MathFindingDetail, VisualFindingDetail


def test_finding_parses_math_and_visual_details():
    math_f = Finding.model_validate(
        {
            "index": 0,
            "review_index": 0,
            "verifier": "math",
            "status": "completed",
            "triage": "fix",
            "is_issue": True,
            "statement": "Total is $80M.",
            "verdict": "Inaccurate",
            "confidence": "high",
            "rationale": "30 + 40 = 70.",
            "math": {
                "reported": "$80M",
                "computed": "$70M",
                "difference": "$10M",
                "kind": "sum",
            },
            "visual": None,
        }
    )
    assert isinstance(math_f.math, MathFindingDetail)
    assert math_f.math.reported == "$80M"
    assert math_f.math.computed == "$70M"
    assert math_f.math.difference == "$10M"
    assert math_f.math.kind == "sum"
    assert math_f.visual is None

    vis_f = Finding.model_validate(
        {
            "index": 1,
            "review_index": 1,
            "verifier": "visual",
            "status": "completed",
            "triage": "fix",
            "is_issue": True,
            "statement": "Margin expanded to 24.5%.",
            "verdict": "Inaccurate",
            "confidence": "high",
            "rationale": "Figure 3 shows 19.2%.",
            "math": None,
            "visual": {
                "figure_label": "Figure 3",
                "figure_value": "19.2%",
                "prose_claim": "24.5%",
            },
        }
    )
    assert isinstance(vis_f.visual, VisualFindingDetail)
    assert vis_f.visual.figure_label == "Figure 3"
    assert vis_f.visual.figure_value == "19.2%"
    assert vis_f.visual.prose_claim == "24.5%"
    assert vis_f.math is None

    # Older servers omitting math/visual parse cleanly with None defaults.
    legacy_f = Finding.model_validate({"index": 2, "verifier": "fact", "status": "completed", "is_issue": False})
    assert legacy_f.math is None
    assert legacy_f.visual is None
