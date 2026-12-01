"""Tenant guard. Every data-access function calls require_tenant_id() first, so a
missing or malformed tenant id raises instead of silently querying everything."""
import re

import config

_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


class TenantError(Exception):
    """Missing, malformed, or unknown tenant id. Request must be rejected."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class CrossTenantError(Exception):
    """A tool call tried to act on a tenant other than the request's tenant."""


def require_tenant_id(tenant_id):
    """Fail closed: return the id only if it is a well-formed non-empty string."""
    # Guardrail: no tenant id means reject (fail closed), never a default or 'all tenants'.
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise TenantError("tenant_id is required", status=400)
    tenant_id = tenant_id.strip()
    # Guardrail: only well-formed ids are accepted.
    if not _TENANT_RE.match(tenant_id):
        raise TenantError("tenant_id is malformed", status=400)
    return tenant_id


def load_tenant(raw_tenant_id):
    """Validate the id and return the tenant's config item (name + conflict rules)."""
    tenant_id = require_tenant_id(raw_tenant_id)
    item = config.table(config.TENANTS_TABLE).get_item(Key={"tenant_id": tenant_id}).get("Item")
    # Guardrail: an id that is not in the Tenants table is unknown, so reject it (403).
    if not item:
        raise TenantError("unknown tenant", status=403)
    return item
