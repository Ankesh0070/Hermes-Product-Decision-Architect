"""The page registry: one row per console page. Pure data, so tests can check it against the API's own policy."""
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class PageSpec:
    key: str
    title: str
    icon: str
    file: str                       # relative to ui/ (the folder of streamlit_app.py)
    url_path: str
    section: str
    permission: Optional[str]       # None: everyone signed in may open it; sections inside check their own
    blurb: str
    default: bool = False


PAGE_SPECS = (
    PageSpec("overview", "Overview", "📊", "console_pages/overview.py", "overview", "Operate", "decision:read",
             "Decisions, pending work, evidence quality and system health at a glance.", default=True),
    PageSpec("reviews", "Review queue", "📝", "console_pages/reviews.py", "reviews", "Operate", "decision:read",
             "Evidence waiting for a human decision: approve, acknowledge warnings, or reject with a reason."),
    PageSpec("decisions", "Decisions", "📚", "console_pages/decisions.py", "decisions", "Inspect", "decision:read",
             "Every approved decision version, with filters."),
    PageSpec("detail", "Decision detail", "🔎", "console_pages/detail.py", "detail", "Inspect", "decision:read",
             "One decision: evidence, validation, metric changes, contradictions, intelligence."),
    PageSpec("timeline", "Version timeline", "🧬", "console_pages/timeline.py", "timeline", "Inspect", "decision:read",
             "The immutable, hash-chained history of one product's decisions."),
    PageSpec("audit", "Audit log", "🧾", "console_pages/audit.py", "audit", "Inspect", "audit:read",
             "Who did what, when, and under which request id."),
    PageSpec("operations", "Operations", "🛠️", "console_pages/operations.py", "operations", "System", None,
             "Health, metrics, backup status and recent errors."),
    PageSpec("workbench", "Workbench", "🧪", "console_pages/workbench.py", "workbench", "System", None,
             "Create a product, or turn new evidence into an AI proposal."),
)

# Which roles hold a permission today (docs/SECURITY.md). Used only to tell an operator whom to ask; the server
# decides what is actually allowed. tests/test_console_ui_logic.py compares this table with the API's own policy.
ROLES_WITH = {
    "decision:read": ("viewer", "analyst", "approver", "auditor", "admin"),
    "intelligence:read": ("viewer", "analyst", "approver", "auditor", "admin"),
    "audit:read": ("auditor", "admin"),
    "security:read": ("auditor", "admin"),
    "metrics:read": ("auditor", "admin"),
    "decision:approve": ("approver", "admin"),
    "product:create": ("approver", "admin"),
    "evidence:write": ("analyst", "approver", "admin"),
    "review:write": ("analyst", "approver", "admin"),
    "draft:write": ("analyst", "approver", "admin"),
    "proposal:write": ("analyst", "approver", "admin"),
}


def spec(key: str) -> PageSpec:
    return next(p for p in PAGE_SPECS if p.key == key)
