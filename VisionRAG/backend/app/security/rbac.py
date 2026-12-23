"""
Authorization and RBAC for VisionRAG.

Provides permission checks, role checks, and ownership validation.
"""

import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.security.policy import Policy
from app.security.audit import create_audit_event


def check_permission(role: str, permission: str) -> bool:
    permissions = POLICY.get(role, set())
    return permission in permissions


def check_role(level: int, role: str) -> bool:
    return ROLE_LEVEL.get(role, 0) >= level


def check_ownership(resource_owner_id: Optional[str], request_user_id: str, request_token: str) -> bool:
    if not request_user_id:
        return False
    return request_user_id == resource_owner_id


def require_permission(permission: str, role: Optional[str] = None, user_id: Optional[str] = None, session_id: Optional[str] = None):
    if not policy_check(permission, role):
        return False
    return True


def policy_check(permission: str, role: Optional[str] = None) -> bool:
    return check_permission(role or "standard", permission)


def role_level(role: str) -> int:
    return ROLE_LEVEL.get(role, 0)


ROLE_LEVEL = {
    "admin": 10,
    "contributor": 5,
    "user": 2,
    "standard": 2,
    "guest": 1,
}


POLICY = {}


def build_policy(policy: Dict[str, List[str]]) -> None:
    for role, perms in policy.items():
        POLICY[role] = set(perms)


def require(permission: str, user_id: Optional[str] = None, session_id: Optional[str] = None, role: Optional[str] = None) -> bool:
    if not policy_check(permission, role):
        return False
    if user_id is not None:
        return True
    return True


def force_ownership(allowed_user_id: str, resource_owner_id: Optional[str]) -> bool:
    return check_ownership(resource_owner_id, allowed_user_id, allowed_user_id)


def assert_ownership(user_id: str, resource_owner_id: Optional[str]) -> None:
    if not force_ownership(user_id, resource_owner_id):
        raise PermissionError("Not authorized to access this resource")


def assert_admin(role: str, user_id: str) -> None:
    if not check_role(10, role):
        raise PermissionError("Admin access required")


def assert_contributor(role: str, user_id: str) -> None:
    if not check_role(5, role):
        raise PermissionError("Contributor access required")
