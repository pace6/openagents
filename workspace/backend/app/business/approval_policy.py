"""Decide which saved approval safeguards apply to an action."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

POLICY_ALLOW = "allow"
POLICY_BLOCK = "block"
POLICY_ANY = "any"
POLICY_ADMIN = "admin"
POLICY_OWNER = "owner"
POLICY_MEMBER = "member"
POLICIES = (POLICY_ALLOW, POLICY_ANY, POLICY_ADMIN, POLICY_OWNER, POLICY_BLOCK, POLICY_MEMBER)

ActionKind = Literal["deploy", "spend", "external_send", "repo_read", "repo_write", "data_delete", "shell", "other"]
KIND_LABELS = {
    "deploy": "Deploy to production",
    "spend": "Spend money or call paid APIs",
    "external_send": "Send email or messages to customers",
    "repo_read": "Read repositories",
    "repo_write": "Open pull requests or push branches",
    "data_delete": "Delete data",
    "shell": "Run commands with side effects",
    "other": "Anything else the agent is unsure of",
}
KINDS = tuple(KIND_LABELS)
DEFAULT_ASK_KINDS = frozenset(kind for kind in KINDS if kind != "repo_read")
RISKS = ("low", "medium", "high")
WORKSPACE_SCOPE = "*"
REQUIRED_MIN_ROLE = {POLICY_ANY: "member", POLICY_ADMIN: "admin", POLICY_OWNER: "owner"}
ROLE_RANK = {"guest": 0, "viewer": 1, "member": 2, "admin": 3, "owner": 4}
POLICY_STRENGTH = {policy: index for index, policy in enumerate(POLICIES)}


class ApprovalRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class PolicyRule:
    kind: str
    policy: str
    description: str | None = None
    approver_email: str | None = None


def normalize_email(email: str | None) -> str | None:
    return (email or "").strip().lower() or None


def validate_rules(rules: list[PolicyRule], role_for: Callable[[str | None], str | None]) -> list[dict]:
    if len(rules) > len(KINDS) + 20 or sum(rule.kind.startswith("custom:") for rule in rules) > 20:
        raise ApprovalRefused(400, "At most 20 custom policies are supported")
    seen = set()
    cleaned = []
    for rule in rules:
        if rule.kind in seen:
            raise ApprovalRefused(400, "Policy identifiers must be unique")
        seen.add(rule.kind)
        custom = rule.kind.startswith("custom:")
        if custom:
            if len(rule.kind) > 80 or not (rule.description or "").strip() or len(rule.description) > 1000:
                raise ApprovalRefused(400, "Custom policies need a description of 1–1000 characters")
        elif rule.kind not in KINDS or rule.description is not None:
            raise ApprovalRefused(400, "Unknown action kind")
        if rule.policy == POLICY_MEMBER:
            if not custom:
                raise ApprovalRefused(400, "Specific members require a custom policy")
            email = normalize_email(rule.approver_email)
            role = role_for(email)
            if not email or role not in ("member", "admin", "owner"):
                raise ApprovalRefused(400, "Choose a current workspace member who can approve")
        elif rule.approver_email:
            raise ApprovalRefused(400, "An approver is only used for specific-member policies")
        if rule.policy not in POLICIES:
            raise ApprovalRefused(400, f"policy must be one of: {', '.join(POLICIES)}")
        cleaned.append(clean_rule(rule.kind, rule.policy, rule.description, rule.approver_email))
    return cleaned


def clean_rule(kind, policy, description, approver_email):
    return {"kind": kind, "policy": policy,
            **({"description": description.strip()} if description else {}),
            **({"approver_email": normalize_email(approver_email)} if policy == POLICY_MEMBER else {})}


def effective_rules(workspace_rules: list, channel_rules: list) -> list:
    legacy, custom = {}, []
    for rules, source in ((workspace_rules, "workspace"), (channel_rules, "channel")):
        for rule in rules or []:
            if rule.get("policy") not in POLICIES:
                continue
            kind = rule.get("kind", "")
            if kind.startswith("custom:") and rule.get("description"):
                custom.append({**rule, "label": rule["description"], "source": source})
            elif kind in KIND_LABELS:
                legacy[kind] = {**rule, "label": KIND_LABELS[kind],
                                "description": KIND_LABELS[kind], "source": source}
    return [*legacy.values(), *custom]


def policy_for(rules: list, kind: str) -> str:
    for rule in rules:
        if rule["kind"] == kind:
            return rule["policy"]
    for rule in rules:
        if rule["kind"] == "other":
            return rule["policy"]
    return POLICY_ALLOW


def evaluate_policy(rules: list, kind: str, action: str, details: str | None, match: Callable, *,
                    requirements: dict | None = None) -> tuple[str, str | None]:
    legacy = [rule for rule in rules if not rule["kind"].startswith("custom:")]
    baseline = policy_for(legacy, kind) if any(rule["kind"] in (kind, "other") for rule in legacy) else None
    policy = baseline
    custom = [rule for rule in rules if rule.get("description") and rule["kind"].startswith("custom:")]
    if not custom:
        return policy or POLICY_ALLOW, None
    matches = match([{**rule, "kind": str(index)} for index, rule in enumerate(custom)], action, details)
    applied, members = [], set()
    role_required = baseline if baseline in REQUIRED_MIN_ROLE else None
    for index, rule in enumerate(custom):
        result = matches.get(str(index))
        if result == "no_match":
            continue
        requirement = rule["policy"]
        if requirement == POLICY_MEMBER:
            members.add(normalize_email(rule.get("approver_email")))
            requirement = POLICY_ANY
        elif requirement in REQUIRED_MIN_ROLE:
            role_required = (max((role_required, requirement), key=POLICY_STRENGTH.get)
                             if role_required else requirement)
        policy = max((policy, requirement), key=POLICY_STRENGTH.get) if policy else requirement
        suffix = " (could not rule out; safeguard retained)" if result != "match" else ""
        applied.append(rule["description"] + suffix)
    if requirements is not None and members:
        requirements.update(members=sorted(member for member in members if member), approved_by=[],
                            role_required=role_required, role_approved=False)
    return policy or POLICY_ALLOW, ("Custom policies applied: " + "; ".join(applied)) if applied else None


def role_can_resolve(role: str | None, required_role: str) -> bool:
    return ROLE_RANK.get(role or "", -1) >= ROLE_RANK[REQUIRED_MIN_ROLE.get(required_role, "member")]


def can_resolve(approval, actor_id: str | None, role: str | None) -> bool:
    requirements = approval.policy_requirements or {}
    actor = normalize_email(actor_id)
    if requirements.get("owner_only"):
        return bool(actor) and actor != "token" and actor == normalize_email(approval.assignee_email)
    if requirements.get("members"):
        if not actor or actor == "token" or not role_can_resolve(role, POLICY_ANY):
            return False
        if actor in requirements.get("approved_by", []):
            return False
        return actor in requirements["members"] or bool(
            requirements.get("role_required") and not requirements.get("role_approved")
            and role_can_resolve(role, requirements["role_required"]))
    if approval.assignee_email and actor == normalize_email(approval.assignee_email):
        return role_can_resolve(role, approval.required_role)
    if not role_can_resolve(role, approval.required_role):
        return False
    return not approval.assignee_email or ROLE_RANK.get(role or "", -1) >= ROLE_RANK["admin"]
