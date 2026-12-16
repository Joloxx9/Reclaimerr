"""Merge the Silo branch head with the upstream 0.6.28 migration head.

Revision ID: c7e2a9d4f816
Revises: b4d8f2a6c913, ca83a45dd28c
Create Date: 2026-12-16 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence


revision: str = "c7e2a9d4f816"
down_revision: str | Sequence[str] | None = ("b4d8f2a6c913", "ca83a45dd28c")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
