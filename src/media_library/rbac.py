ROLES = ("viewer", "editor", "administrator")


def _norm(group: str) -> str:
    return group.strip().lstrip("/")


def role_for(header: str | None, groups: dict[str, str]) -> str | None:
    """Args:
        header: value of X-Forwarded-Groups, comma separated; None when absent.
        groups: role name (viewer, editor, administrator) to its group path, as rbac_group_path renders it.

    Returns:
        The highest role whose group the user is in, or None.
    """
    member = {_norm(group) for group in (header or "").split(",") if group.strip()}
    granted = [role for role in ROLES if role in groups and _norm(groups[role]) in member]
    return granted[-1] if granted else None


def allows(role: str | None, needed: str) -> bool:
    return role is not None and ROLES.index(role) >= ROLES.index(needed)
