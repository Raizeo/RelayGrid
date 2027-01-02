"""Tenant identity shared by API authentication and tenant-scoped queries."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class TenantPrincipal:
    tenant_id: UUID
    credential_id: UUID | None = None
    legacy: bool = False
