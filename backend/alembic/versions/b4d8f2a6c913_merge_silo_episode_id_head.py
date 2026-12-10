"""Merge the Silo episode id head with the upstream migration head.

Revision ID: b4d8f2a6c913
Revises: a7c3e1f9b264, 8a3c6e2f5b90
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence


revision: str = "b4d8f2a6c913"
down_revision: str | Sequence[str] | None = ("a7c3e1f9b264", "8a3c6e2f5b90")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
