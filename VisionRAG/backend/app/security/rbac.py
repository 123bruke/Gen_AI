"""
Role-Based Access Control (RBAC) definitions for VisionRAG.

Only roles that fit this application are defined:
- super_admin: full control, including user and role management.
- admin: administrative access to students, logs, knowledge, and system status.
- researcher: standard user plus research/agent tools.
- user: standard authenticated user (own data only).
- guest: anonymous read-only / limited chat access.
"""

from typing import Dict, Set

ROLE_SUPER_ADMIN = "super_admin"
ROLE_ADMIN = "admin"
ROLE_RESEARCHER = "researcher"
ROLE_USER = "user"
ROLE_GUEST = "guest"

PERMISSIONS: Dict[str, str] = {
    "profile:read": "Read own profile and security history",
    "profile:write": "Update own profile and password",
    "chat:use": "Use the chat and RAG endpoints",
    "uploads:read_own": "Read and download own uploaded files",
    "uploads:write_own": "Upload files to own account",
    "research:read": "Use research and search agents",
    "students:read": "View student portal records",
    "students:manage": "Create, update, and delete student records",
    "logs:read": "Read system logs and audit logs",
    "knowledge:read": "Read seeded educational knowledge",
    "knowledge:manage": "Seed and manage educational knowledge",
    "cache:read": "View cache statistics",
    "system:status": "View database and system status",
    "users:read": "List user accounts",
    "users:manage": "Activate, deactivate, or delete user accounts",
    "roles:manage": "Assign and revoke user roles",
    "audit:read": "Read security audit events for all users",
}

USER_PERMISSIONS: Set[str] = {
    "profile:read",
    "profile:write",
    "chat:use",
    "uploads:read_own",
    "uploads:write_own",
    "research:read",
    "knowledge:read",
}

RESEARCHER_PERMISSIONS: Set[str] = USER_PERMISSIONS | {
    "research:read",
    "knowledge:read",
}

ADMIN_PERMISSIONS: Set[str] = RESEARCHER_PERMISSIONS | {
    "students:read",
    "students:manage",
    "logs:read",
    "knowledge:manage",
    "cache:read",
    "system:status",
    "users:read",
    "audit:read",
}

SUPER_ADMIN_PERMISSIONS: Set[str] = ADMIN_PERMISSIONS | {
    "users:manage",
    "roles:manage",
}

GUEST_PERMISSIONS: Set[str] = {"chat:use", "knowledge:read"}

ROLE_PERMISSIONS: Dict[str, Set[str]] = {
    ROLE_GUEST: GUEST_PERMISSIONS,
    ROLE_USER: USER_PERMISSIONS,
    ROLE_RESEARCHER: RESEARCHER_PERMISSIONS,
    ROLE_ADMIN: ADMIN_PERMISSIONS,
    ROLE_SUPER_ADMIN: SUPER_ADMIN_PERMISSIONS,
}

ROLE_DESCRIPTIONS: Dict[str, str] = {
    ROLE_SUPER_ADMIN: "Full system access including user and role management",
    ROLE_ADMIN: "Administrative access to students, logs, knowledge, and status",
    ROLE_RESEARCHER: "Standard user with research tools access",
    ROLE_USER: "Standard authenticated user with access to own data",
    ROLE_GUEST: "Anonymous guest with limited access",
}

# Legacy/alias role names mapped to canonical roles.
ROLE_ALIASES: Dict[str, str] = {
    "student": ROLE_USER,
    "standard": ROLE_USER,
    "member": ROLE_USER,
    "teacher": ROLE_RESEARCHER,
    "moderator": ROLE_ADMIN,
    "administrator": ROLE_ADMIN,
    "superadmin": ROLE_SUPER_ADMIN,
}


def normalize_role(role: str) -> str:
    if not role:
        return ROLE_USER
    normalized = str(role).strip().lower()
    normalized = ROLE_ALIASES.get(normalized, normalized)
    if normalized in ROLE_PERMISSIONS:
        return normalized
    return ROLE_USER


def permissions_for_role(role: str) -> Set[str]:
    canonical = normalize_role(role)
    return set(ROLE_PERMISSIONS.get(canonical, USER_PERMISSIONS))


def role_has_permission(role: str, permission: str) -> bool:
    return permission in permissions_for_role(role)
