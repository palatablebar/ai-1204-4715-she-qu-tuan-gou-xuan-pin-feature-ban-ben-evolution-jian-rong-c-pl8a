"""Unit tests for M1 contract_catalog (TRAP-25 effective window overlap, TRAP-26 optimistic locking)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import (
    ContractCatalogService,
    ContractUpgradeRequest,
    FeatureFieldSpec,
    OptimisticLockError,
    WindowOverlapError,
)
from grocery_feat_mesh.core import MeshVault


class TestContractCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = ContractCatalogService(self.vault)
        self.v1_fields = (
            FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
            FeatureFieldSpec("gmv_sum_30d", "float", True, 0.0),
        )
        self.v2_fields = (
            FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
            FeatureFieldSpec("repurchase_rate_14d", "float", True, 0.0),
            FeatureFieldSpec("gmv_sum_30d", "float", True, 0.0),
        )

    def tearDown(self) -> None:
        self.vault.close()

    def test_register_and_resolve_half_open_effective_window(self) -> None:
        v1 = self.service.register_contract(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=self.v1_fields,
        )
        v2 = self.service.register_contract(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=self.v2_fields,
        )
        self.assertEqual(v1.lock_version, 1)
        self.assertEqual(v2.lock_version, 1)
        # Boundary 2026-06-01T00:00:00Z belongs strictly to v2 under [start, end)
        resolved_before = self.service.resolve_active_contract("captain_core", "2026-05-31T23:59:59Z")
        resolved_boundary = self.service.resolve_active_contract("captain_core", "2026-06-01T00:00:00Z")
        self.assertEqual(resolved_before.schema_version, "v1")
        self.assertEqual(resolved_boundary.schema_version, "v2")

    def test_reject_overlapping_effective_windows_trap_25(self) -> None:
        """TRAP-25: intersecting active effective windows must be rejected and flagged."""
        self.service.register_contract(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-15T00:00:00Z",
            fields=self.v1_fields,
        )
        with self.assertRaises(WindowOverlapError):
            self.service.register_contract(
                contract_id="captain_core",
                schema_version="v2",
                effective_from="2026-06-01T00:00:00Z",
                effective_to="2026-12-01T00:00:00Z",
                fields=self.v2_fields,
            )
        # Allow override only for audit verification, then confirm conflict report flags exact overlap
        self.service.register_contract(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-01T00:00:00Z",
            fields=self.v2_fields,
            allow_overlap=True,
        )
        report = self.service.check_window_overlaps("captain_core")
        self.assertTrue(report.has_conflict)
        self.assertEqual(len(report.conflicts), 1)
        self.assertEqual(report.conflicts[0].overlap_start, "2026-06-01T00:00:00Z")
        self.assertEqual(report.conflicts[0].overlap_end, "2026-06-15T00:00:00Z")

    def test_adjacent_windows_have_zero_conflict_trap_25(self) -> None:
        """TRAP-25: adjacent [t0, t1) and [t1, t2) windows do not collide."""
        self.service.register_contract(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-04-01T00:00:00Z",
            fields=self.v1_fields,
        )
        self.service.register_contract(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-04-01T00:00:00Z",
            effective_to="2026-07-01T00:00:00Z",
            fields=self.v2_fields,
        )
        report = self.service.check_window_overlaps("captain_core")
        self.assertFalse(report.has_conflict)
        self.assertEqual(len(report.conflicts), 0)

    def test_upgrade_contract_optimistic_lock_rejects_stale_commit_trap_26(self) -> None:
        """TRAP-26: optimistic lock rejects stale lock_version upgrade commit."""
        v1 = self.service.register_contract(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=self.v1_fields,
        )
        first_req = ContractUpgradeRequest(
            contract_id="captain_core",
            from_version="v1",
            target_version="v2",
            expected_lock_version=v1.lock_version,
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-01T00:00:00Z",
            fields=self.v2_fields,
        )
        result = self.service.upgrade_contract(first_req)
        self.assertEqual(result.contract.lock_version, 2)
        self.assertEqual(result.added_fields, ("repurchase_rate_14d",))
        self.assertFalse(result.breaking_change)

        # Second concurrent caller still holding lock_version=1 must be rejected
        stale_req = ContractUpgradeRequest(
            contract_id="captain_core",
            from_version="v1",
            target_version="v2_alt",
            expected_lock_version=1,
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-01T00:00:00Z",
            fields=self.v2_fields,
        )
        with self.assertRaises(OptimisticLockError):
            self.service.upgrade_contract(stale_req)

    def test_schema_diff_flags_breaking_removal(self) -> None:
        v1 = self.service.register_contract(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=self.v2_fields,
        )
        req = ContractUpgradeRequest(
            contract_id="captain_core",
            from_version="v1",
            target_version="v2",
            expected_lock_version=v1.lock_version,
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-01T00:00:00Z",
            fields=self.v1_fields,
        )
        res = self.service.upgrade_contract(req)
        self.assertTrue(res.breaking_change)
        self.assertEqual(res.removed_fields, ("repurchase_rate_14d",))

    def test_invalid_window_and_duplicate_field_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.register_contract(
                contract_id="captain_core",
                schema_version="v1",
                effective_from="2026-06-01T00:00:00Z",
                effective_to="2026-06-01T00:00:00Z",
                fields=self.v1_fields,
            )
        dup_fields = (
            FeatureFieldSpec("repurchase_rate_7d", "float"),
            FeatureFieldSpec("repurchase_rate_7d", "float"),
        )
        with self.assertRaises(ValueError):
            self.service.register_contract(
                contract_id="captain_core",
                schema_version="v1",
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2026-06-01T00:00:00Z",
                fields=dup_fields,
            )


if __name__ == "__main__":
    unittest.main()
