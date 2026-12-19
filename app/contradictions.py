"""Does the new evidence contradict what the approved decision claims?"""
import json
import operator

OPS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
POSITIVE_VERDICTS = {"GO", "KEEP", "REVISED"}   # decision says "this is working / ship it"
NEGATIVE_VERDICTS = {"NO_GO", "HOLD", "REVERSED"}


def detect_contradictions(decision: dict, calc: dict, comparability: str) -> dict:
    """decision: row with verdict + criteria_json. Returns {reliable, items[]}.
    Items are still produced when not comparable, but flagged unreliable."""
    items = []
    verdict = decision["verdict"]
    criteria = json.loads(decision["criteria_json"]) if decision.get("criteria_json") else None

    if criteria:
        op, th = OPS[criteria["operator"]], criteria["threshold"]
        met = op(calc["evidence_rate"], th)
        was_met = op(calc["baseline_rate"], th)
        label = f"{criteria['operator']} {th:.4g}"
        if verdict in POSITIVE_VERDICTS and not met:
            items.append({"code": "CRITERION_FAILED", "severity": "HIGH",
                          "message": f"Decision '{verdict}' tha, par naya rate {calc['evidence_rate']:.4g} criterion ({label}) fail karta hai."})
        if verdict in NEGATIVE_VERDICTS and met:
            items.append({"code": "CRITERION_NOW_MET", "severity": "HIGH",
                          "message": f"Decision '{verdict}' tha, par naya rate {calc['evidence_rate']:.4g} ab criterion ({label}) pass karta hai."})
        if was_met and not met:
            items.append({"code": "CRITERION_FLIPPED_TO_FAIL", "severity": "MEDIUM",
                          "message": "Baseline criterion pass karta tha, naya evidence fail karta hai."})
        if not was_met and met:
            items.append({"code": "CRITERION_FLIPPED_TO_PASS", "severity": "MEDIUM",
                          "message": "Baseline criterion fail karta tha, naya evidence pass karta hai."})
    else:
        items.append({"code": "NO_CRITERIA", "severity": "INFO",
                      "message": "Is decision ke saath koi numeric criterion saved nahi hai, isliye pass/fail check nahi hua."})

    if calc["significant"]:
        if calc["direction"] == "down" and verdict in POSITIVE_VERDICTS:
            items.append({"code": "SIGNIFICANT_DROP", "severity": "HIGH",
                          "message": f"Positive decision ke baad metric statistically significant gira ({calc['absolute_change_pp']:+.2f} pp)."})
        if calc["direction"] == "up" and verdict in NEGATIVE_VERDICTS:
            items.append({"code": "SIGNIFICANT_RISE", "severity": "HIGH",
                          "message": f"Negative decision ke baad metric statistically significant badha ({calc['absolute_change_pp']:+.2f} pp)."})

    return {"reliable": comparability != "NOT_COMPARABLE", "items": items}
