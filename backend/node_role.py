import os


VALID_NODE_ROLES = {"primary", "standby"}


def node_role() -> str:
    role = os.getenv("ARBITROLY_NODE_ROLE", "primary").strip().lower()
    if role not in VALID_NODE_ROLES:
        return "standby"
    return role


def is_primary_node() -> bool:
    return node_role() == "primary"


def primary_required_message(action: str = "execution") -> str:
    return f"{action} is disabled on ARBITROLY_NODE_ROLE={node_role()}"
