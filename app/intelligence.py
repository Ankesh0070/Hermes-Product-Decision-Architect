"""Decision Intelligence Layer: turns a review's numbers into findings, a trend, a confidence score,
a severity level and an executive recommendation.

Pure code, no LLM, no randomness. Everything is derived from stored data and the engine's own
calculations, so a review result can be re-derived and audited. The layer is ADVISORY: it never
changes gates or approval rules; a human still approves every new version.

Heuristics (clearly labelled as such in the output): confidence score and severity thresholds are
documented conventions, not probabilities.
"""
import json
import math

from . import config
from .calculations import trend_test, wilson_interval
from .contradictions import NEGATIVE_VERDICTS, OPS, POSITIVE_VERDICTS

SEVERITY_ORDER = ["NONE", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
_RANK = {s: i for i, s in enumerate(SEVERITY_ORDER)}
_ENGINE_SEVERITY = {"HIGH": "HIGH", "MEDIUM": "MEDIUM", "INFO": "INFO"}
MIN_TREND_POINTS = 3
MAX_CONFIDENCE = 0.95   # never claim certainty from observational data
VERSION = 1


# ---------- observations & trend ----------
def collect_observations(conn, product_id: int, extra: dict | None = None) -> list[dict]:
    """Every usable measurement of the metric for this product: each decision version's baseline plus
    every non-BLOCKED, non-REJECTED review, plus `extra` (a measurement not stored yet, e.g. the evidence being
    reviewed right now). Same window + counts is counted once (a version approved from a review is the same
    measurement as that review)."""
    obs, seen = [], set()

    def add(label, r):
        key = (r["window_start"], r["window_end"], r["numerator"], r["denominator"])
        if key not in seen:
            seen.add(key)
            obs.append({"label": label, "window_start": r["window_start"], "window_end": r["window_end"],
                        "numerator": r["numerator"], "denominator": r["denominator"]})

    for v in conn.execute("SELECT * FROM decision_versions WHERE product_id=? ORDER BY version", (product_id,)):
        add(f"v{v['version']}", {"window_start": v["window_start"], "window_end": v["window_end"],
                                 "numerator": v["baseline_numerator"], "denominator": v["baseline_denominator"]})
    for r in conn.execute("""SELECT * FROM decision_reviews WHERE product_id=? AND status<>'REJECTED'
                             AND validation_status<>'BLOCKED' ORDER BY id""", (product_id,)):
        add(f"review#{r['id']}", r)
    if extra:
        add("naya evidence", extra)
    return obs


def analyze_trend(observations: list[dict]) -> dict:
    obs = sorted(observations, key=lambda o: (o["window_end"], o["window_start"]))
    points = [{"label": o["label"], "window": [o["window_start"], o["window_end"]],
               "rate": o["numerator"] / o["denominator"], "n": o["denominator"]} for o in obs]
    out = {"n_points": len(obs), "points": points, "direction": "INSUFFICIENT_DATA", "reliable": False,
           "slope_pp_per_period": None, "z": None, "p_value": None, "significant": False,
           "consecutive_declines": 0, "consecutive_improvements": 0, "overlapping_windows": False,
           "method": "Cochran-Armitage trend test over time-ordered windows"}
    if len(obs) < MIN_TREND_POINTS:
        out["note"] = f"Trend ke liye kam se kam {MIN_TREND_POINTS} measurements chahiye, abhi {len(obs)} hain."
        return out

    out["overlapping_windows"] = any(
        a["window_start"] <= b["window_end"] and b["window_start"] <= a["window_end"]
        for i, a in enumerate(obs) for b in obs[i + 1:])
    rates = [p["rate"] for p in points]
    k = len(rates)
    xbar, ybar = (k - 1) / 2, sum(rates) / k
    out["slope_pp_per_period"] = 100 * sum((i - xbar) * (r - ybar) for i, r in enumerate(rates)) / sum((i - xbar) ** 2 for i in range(k))
    for i in range(k - 1, 0, -1):
        if rates[i] < rates[i - 1]:
            out["consecutive_declines"] += 1
        else:
            break
    for i in range(k - 1, 0, -1):
        if rates[i] > rates[i - 1]:
            out["consecutive_improvements"] += 1
        else:
            break
    t = trend_test([(o["numerator"], o["denominator"]) for o in obs])
    out.update(z=t["z"], p_value=t["p_value"], significant=t["significant"])
    out["direction"] = ("DECLINING" if t["z"] < 0 else "IMPROVING") if t["significant"] else "STABLE"
    out["reliable"] = not out["overlapping_windows"]
    if out["overlapping_windows"]:
        out["note"] = "Windows overlap karti hain: samples independent nahi, trend bharosemand nahi."
    return out


# ---------- findings & severity ----------
def _ci_vs_criterion(criteria, ci):
    """'PASSES' / 'FAILS' only when the whole confidence interval is on one side of the threshold."""
    op, th = criteria["operator"], criteria["threshold"]
    lo, hi = ci
    if op in (">=", ">"):
        if OPS[op](lo, th):
            return "PASSES"
        if not OPS[op](hi, th):
            return "FAILS"
    else:
        if OPS[op](hi, th):
            return "PASSES"
        if not OPS[op](lo, th):
            return "FAILS"
    return "UNCLEAR"


def build_findings(decision: dict, ev: dict, result: dict, trend: dict) -> list[dict]:
    """Engine contradictions (reclassified onto the severity scale) plus confidence-interval and trend detectors."""
    findings = [{"code": i["code"], "source": "contradiction_engine", "severity": _ENGINE_SEVERITY[i["severity"]],
                 "message": i["message"]} for i in (result["contradictions"] or {}).get("items", [])]
    verdict = decision["verdict"]
    criteria = json.loads(decision["criteria_json"]) if decision.get("criteria_json") else None
    ci = wilson_interval(ev["numerator"], ev["denominator"])
    if criteria:
        where = _ci_vs_criterion(criteria, ci)
        label = f"{criteria['operator']} {criteria['threshold']:.4g}"
        ci_txt = f"95% CI {ci[0]:.1%}..{ci[1]:.1%}"
        if verdict in POSITIVE_VERDICTS and where == "FAILS":
            findings.append({"code": "CRITERION_FAILED_CONFIDENTLY", "source": "intelligence", "severity": "CRITICAL",
                             "message": f"Poora {ci_txt} criterion ({label}) ke galat taraf hai: ye sirf noise nahi lagta."})
        elif verdict in NEGATIVE_VERDICTS and where == "PASSES":
            findings.append({"code": "CRITERION_PASSED_CONFIDENTLY", "source": "intelligence", "severity": "HIGH",
                             "message": f"Negative decision ke baad poora {ci_txt} criterion ({label}) pass karta hai."})
        elif verdict in POSITIVE_VERDICTS and where == "UNCLEAR" and OPS[criteria["operator"]](ev["numerator"] / ev["denominator"], criteria["threshold"]):
            findings.append({"code": "CRITERION_AT_RISK", "source": "intelligence", "severity": "LOW",
                             "message": f"Point estimate criterion ({label}) pass karta hai, par {ci_txt} threshold ko cross karta hai."})
    if trend["reliable"] and trend["direction"] == "DECLINING" and verdict in POSITIVE_VERDICTS:
        findings.append({"code": "TREND_AGAINST_DECISION", "source": "intelligence", "severity": "MEDIUM",
                         "message": f"Positive decision hai, par {trend['n_points']} measurements mein metric lagatar gir raha hai "
                                    f"({trend['slope_pp_per_period']:+.2f} pp/period)."})
    if trend["reliable"] and trend["direction"] == "IMPROVING" and verdict in NEGATIVE_VERDICTS:
        findings.append({"code": "TREND_AGAINST_DECISION", "source": "intelligence", "severity": "MEDIUM",
                         "message": f"Negative decision hai, par {trend['n_points']} measurements mein metric lagatar sudhar raha hai "
                                    f"({trend['slope_pp_per_period']:+.2f} pp/period)."})
    return findings


def classify_severity(findings: list[dict], evidence_status: str, small_sample: bool) -> dict:
    """NONE < LOW < MEDIUM < HIGH < CRITICAL, or UNASSESSED when the evidence was BLOCKED.
    INFO findings never raise the level. Caps: small sample -> at most MEDIUM; WARNING evidence -> at most HIGH."""
    if evidence_status == "BLOCKED":
        return {"level": "UNASSESSED", "drivers": [], "caps_applied": [],
                "reason": "Evidence BLOCKED hai: severity assess nahi ho sakti."}
    ranked = [f for f in findings if f["severity"] in _RANK]
    level = max((f["severity"] for f in ranked), key=_RANK.get, default="NONE")
    drivers = [f["code"] for f in ranked if f["severity"] == level and level != "NONE"]
    caps = []
    for cond, cap, why in ((small_sample, "MEDIUM", "SMALL_SAMPLE"), (evidence_status == "WARNING", "HIGH", "WARNING_EVIDENCE")):
        if cond and _RANK[level] > _RANK[cap]:
            level, caps = cap, caps + [why]
    return {"level": level, "drivers": drivers, "caps_applied": caps, "reason": None}


# ---------- confidence ----------
def confidence_score(evidence_status: str, issues: list[dict], calc: dict | None, trend: dict) -> dict:
    """0-100 heuristic: how much to trust this review's numbers. NOT a probability.
    score = 100 * clamp(data_quality * (0.5*sample_size + 0.5*signal_clarity) + trend_modifier), capped at 95
      data_quality   VALID 1.0; WARNING 1 - 0.2 per warning (min 0.4); BLOCKED -> score 0
      sample_size    min(1, sqrt(min(n_baseline, n_evidence) / (10 * MIN_N)))
      signal_clarity significant change: 1 - p_value; otherwise 1 - (CI half-width / 10 pp), min 0
      trend_modifier +0.05 if a reliable significant trend agrees with the change, -0.10 if it conflicts
    Labels: HIGH >= 75, MEDIUM >= 50, else LOW."""
    method = "heuristic"
    if evidence_status == "BLOCKED" or calc is None:
        return {"score": 0.0, "label": "NONE", "method": method, "components": {},
                "explanation": ["Evidence BLOCKED hai: confidence nahi nikala ja sakta."]}
    warnings = sum(1 for i in issues if i["severity"] == "WARNING")
    quality = 1.0 if evidence_status == "VALID" else max(0.4, 1 - 0.2 * warnings)
    n_eff = min(calc["baseline_n"], calc["evidence_n"])
    sample = min(1.0, math.sqrt(n_eff / (10 * config.MIN_N)))
    half = (calc["ci95_diff_pp"][1] - calc["ci95_diff_pp"][0]) / 2
    clarity = (1 - calc["p_value"]) if calc["significant"] else max(0.0, 1 - half / 10)
    agreement = "NEUTRAL"
    if trend["reliable"] and trend["direction"] in ("DECLINING", "IMPROVING") and calc["direction"] != "flat":
        same = (trend["direction"] == "DECLINING") == (calc["direction"] == "down")
        agreement = "SUPPORTS" if same else "CONFLICTS"
    modifier = {"SUPPORTS": 0.05, "CONFLICTS": -0.10, "NEUTRAL": 0.0}[agreement]
    raw = quality * (0.5 * sample + 0.5 * clarity) + modifier
    score = round(100 * min(MAX_CONFIDENCE, max(0.0, raw)), 1)
    label = "HIGH" if score >= 75 else "MEDIUM" if score >= 50 else "LOW"
    return {"score": score, "label": label, "method": method,
            "components": {"data_quality": round(quality, 3), "sample_size": round(sample, 3),
                           "signal_clarity": round(clarity, 3), "trend_agreement": agreement,
                           "trend_modifier": modifier},
            "explanation": [f"Data quality {quality:.2f} ({evidence_status}, {warnings} warning).",
                            f"Sample size factor {sample:.2f} (kam se kam n = {n_eff}, MIN_N={config.MIN_N}).",
                            f"Signal clarity {clarity:.2f} ({'significant change' if calc['significant'] else 'change significant nahi, CI width se'}).",
                            f"Trend: {agreement.lower()} ({trend['direction']})."]}


# ---------- executive recommendation ----------
_URGENCY = {"CRITICAL": "IMMEDIATE", "HIGH": "SOON", "MEDIUM": "SCHEDULED"}
_HEADLINE = {
    "FIX_EVIDENCE": "Verdict: ye evidence use nahi ho sakta; pehle isse sudharo.",
    "COLLECT_MORE_EVIDENCE": "Verdict: abhi pakka kuch nahi kaha ja sakta; evidence ka sample chhota hai.",
    "REVISE_DECISION": "Verdict: decision par dobara vichar karo; naya evidence isse takrata hai.",
    "MONITOR_CLOSELY": "Verdict: decision abhi chal sakta hai, par signals kamzor ho rahe hain; nazar rakho.",
    "CONTINUE": "Verdict: decision abhi bhi theek hai; badlav ki zaroorat nahi.",
}
_STEPS = {
    "FIX_EVIDENCE": ["Issues theek karke sahi evidence ke saath naya review banao.", "Is review ko reject karo."],
    "COLLECT_MORE_EVIDENCE": ["Bada sample ya lamba period ka evidence lao.", "Tab tak decision mat badlo."],
    "REVISE_DECISION": ["Revision (verdict, text, rationale) likho aur approve karne se pehle review karo.",
                        "Approval ke liye 'APPROVE v<n>' phrase chahiye."],
    "MONITOR_CLOSELY": ["Agle period ka evidence jaldi submit karo.", "Trend aur criterion dono par nazar rakho."],
    "CONTINUE": ["Chaaho to naye evidence par baseline re-set (approve) karo, ya aise hi chhod do."],
}


def executive_recommendation(decision: dict, ev: dict, result: dict, findings, severity, confidence, trend) -> dict:
    rec = result["recommendation"]
    level = severity["level"]
    serious_extra = _RANK.get(level, 0) >= _RANK["MEDIUM"]
    action = {"FIX_EVIDENCE": "FIX_EVIDENCE", "NEED_MORE_EVIDENCE": "COLLECT_MORE_EVIDENCE",
              "REVISE_RECOMMENDED": "REVISE_DECISION"}.get(rec) or ("MONITOR_CLOSELY" if serious_extra else "CONTINUE")
    base = result["comparison"]["baseline"]
    facts = [f"Approved decision v{base['version']}: {base['verdict']}, baseline {base['rate']:.1%} "
             f"({base['numerator']}/{base['denominator']}), window {base['window'][0]}..{base['window'][1]}."]
    calcs, assumptions, caveats = [], ["Maan rahe hain ki tracking aur data export sahi hain (ise system verify nahi kar sakta)."], []
    calc = result["calculation"]
    if calc:
        facts.append(f"Naya evidence: {calc['evidence_rate']:.1%} ({ev['numerator']}/{ev['denominator']}), "
                     f"window {ev['window_start']}..{ev['window_end']}, source: {str(ev.get('source') or '').strip() or 'nahi diya'}.")
        calcs += [f"Change {calc['absolute_change_pp']:+.2f} pp"
                  + (f" ({calc['relative_change_pct']:+.1f}% relative)" if calc["relative_change_pct"] is not None else "")
                  + f", 95% CI of difference {calc['ci95_diff_pp'][0]:+.2f}..{calc['ci95_diff_pp'][1]:+.2f} pp.",
                  f"Two-proportion z-test: p = {calc['p_value']:.3g} ({'significant' if calc['significant'] else 'significant nahi'}).",
                  ]
        assumptions.append("Z-test maanta hai ki dono windows ke samples independent hain.")
        if calc["small_sample"]:
            caveats.append(f"Sample chhota hai (min n < {calc['min_n']}): numbers par zyada bharosa mat karo.")
    if trend["direction"] not in ("INSUFFICIENT_DATA",):
        calcs.append(f"Trend ({trend['n_points']} measurements): {trend['direction']}, slope {trend['slope_pp_per_period']:+.2f} pp/period"
                     + (f", p = {trend['p_value']:.3g}." if trend["p_value"] is not None else "."))
    else:
        caveats.append(trend.get("note", "Trend ke liye measurements kam hain."))
    if trend.get("overlapping_windows"):
        caveats.append(trend["note"])
    caveats += [i["message"] for i in result["issues"] if i["severity"] == "WARNING"]
    caveats += [i["message"] for i in result["issues"] if i["severity"] == "BLOCKING"]
    if confidence["label"] == "LOW":
        caveats.append("Confidence kam hai: kisi bade badlav se pehle evidence dobara verify karo.")
    for c in severity["caps_applied"]:
        caveats.append(f"Severity cap laga: {c}.")
    drivers = [f for f in findings if f["code"] in severity["drivers"]]
    humour = ("Sab theek hai, koi drama nahi." if action == "CONTINUE" and level == "NONE" and confidence["label"] == "HIGH" else "")
    return {
        "action": action,
        "urgency": _URGENCY.get(level, "ROUTINE"),
        "headline": f"{_HEADLINE[action]} (severity {level}, confidence {confidence['label']} {confidence['score']:.0f}/100)",
        "rationale": {"facts": facts, "calculations": calcs, "assumptions": assumptions, "caveats": caveats,
                      "drivers": [f"{f['code']}: {f['message']}" for f in drivers]},
        "next_steps": _STEPS[action],
        "light_humour": humour,
        "requires_human_approval": True,
    }


# ---------- entry points ----------
def assess(decision: dict, ev: dict, validation: dict, result: dict, trend: dict) -> dict:
    """Everything the layer adds to a review result. decision = decision_versions row as dict."""
    status = validation["status"]
    calc = result["calculation"]
    findings = [] if status == "BLOCKED" else build_findings(decision, ev, result, trend)
    severity = classify_severity(findings, status, bool(calc and calc["small_sample"]))
    confidence = confidence_score(status, validation["issues"], calc, trend)
    return {"version": VERSION, "findings": findings, "severity": severity, "trend": trend, "confidence": confidence,
            "executive_recommendation": executive_recommendation(decision, ev, result, findings, severity, confidence, trend)}


def snapshot(intel: dict | None) -> dict:
    """Compact form stored in audit rows."""
    if not intel:
        return {}
    ex = intel["executive_recommendation"]
    return {"severity": intel["severity"]["level"], "confidence_score": intel["confidence"]["score"],
            "confidence_label": intel["confidence"]["label"], "executive_action": ex["action"],
            "urgency": ex["urgency"], "trend_direction": intel["trend"]["direction"],
            "finding_codes": [f["code"] for f in intel["findings"]]}
