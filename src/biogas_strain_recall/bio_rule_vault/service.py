"""Public service facade for versioned viability and IPS policy management."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biogas_strain_recall.core import BioWalStore
from .contracts import ActivePolicySnapshot, RuleMutationReceipt, RulePolicyParams
from .rule_registry import RuleRegistryEngine


class BioRuleVaultService:
    """Facade exposing optimistic-locked rule read, publish, rollback, and audit history."""

    def __init__(self, store: BioWalStore, default_config_path: Path | str | None = None) -> None:
        self._store = store
        self._engine = RuleRegistryEngine(store=store, default_config_path=default_config_path)

    def current_policy(self) -> ActivePolicySnapshot:
        return self._engine.get_active_snapshot()

    def list_revisions(self) -> list[dict[str, Any]]:
        return self._engine.list_revisions()

    def validate_policy_dict(self, policy_params: dict[str, Any]) -> RulePolicyParams:
        return RulePolicyParams.from_dict(policy_params)

    def invalidation_status(self) -> dict[str, Any]:
        return self._store.invalidation_hub.stats()

    def publish(
        self,
        expected_version: int,
        policy_params: dict[str, Any],
        effective_from_utc: str,
        effective_until_utc: str,
        reason: str = "policy_update",
        supersede_active: bool = True,
        allow_overlap_audit: bool = False,
        rule_dependency_dag: dict[str, list[str]] | None = None,
    ) -> RuleMutationReceipt:
        return self._engine.publish_rule(
            expected_version=expected_version,
            policy_dict=policy_params,
            effective_from_utc=effective_from_utc,
            effective_until_utc=effective_until_utc,
            reason=reason,
            supersede_active=supersede_active,
            allow_overlap_audit=allow_overlap_audit,
            rule_dependency_dag=rule_dependency_dag,
        )

    def rollback(
        self,
        expected_version: int,
        target_version: int,
        reason: str = "manual_rollback",
    ) -> RuleMutationReceipt:
        return self._engine.rollback_rule(
            expected_version=expected_version,
            target_version=target_version,
            reason=reason,
        )
