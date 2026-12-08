from pydantic import BaseModel


class ModuleAccessSet(BaseModel):
    module_keys: list[str]
    # Granted keys that are view-only (can't edit). Omit to keep each
    # key's current setting (e.g. the Module Assignment page, which
    # doesn't edit this).
    read_only_keys: list[str] | None = None
    # Payroll: the payroll groups they may work on ([] = all). Omit to
    # keep what they had.
    payroll_groups: list[str] | None = None
    # Granted keys where they see everyone's records, not only the ones
    # they encoded (e.g. "finance.finance_expenses"). Omit to keep each
    # key's current setting.
    view_all_keys: list[str] | None = None
    # Trip Dashboard: the hubs (Store ids) whose trips they see ([] = all).
    # Omit to keep what they had.
    hub_ids: list[int] | None = None


class RoleDefaultsSet(BaseModel):
    """Administrator -> Role Access: a role's default modules."""

    module_keys: list[str]
    read_only_keys: list[str] = []
