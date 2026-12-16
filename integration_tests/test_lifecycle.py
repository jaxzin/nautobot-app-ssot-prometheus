"""Exercise raw history validation with native Nautobot imports and no source I/O."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from integration_tests.fixtures import EnumeratedHistory
from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding
from nautobot_ssot_prometheus.integrations.node_exporter.lifecycle import (
    AbsenceEvidence,
)


class AbsenceEvidenceTests(SimpleTestCase):
    def evidence(self, history, *, at=14000):
        binding = Binding.from_dict(
            "00000000-0000-4000-8000-000000000001",
            {
                "integration_id": "00000000-0000-4000-8000-000000000002",
                "namespace_id": "00000000-0000-4000-8000-000000000003",
                "target_labels": {"job": "node", "instance": "test-target"},
                "interface_include": ["eth*"],
                "interface_exclude": [],
            },
        )
        outcome = SimpleNamespace(
            binding=binding,
            target=SimpleNamespace(labels=binding.target_labels, scrape_interval=30),
            projection=SimpleNamespace(
                interfaces_complete=True, addresses_complete=True
            ),
        )
        return AbsenceEvidence(history, outcome, 10000, at)

    def test_independently_timed_enumeration_can_confirm_absence(self):
        evidence = self.evidence(EnumeratedHistory(14000, enumeration_offset=-2))
        self.assertTrue(evidence.confirmed(interface="eth0"))
        self.assertTrue(evidence.confirmed(interface="eth0", address="192.0.2.10"))

    def test_missing_enumeration_sample_waits_instead_of_requiring_equal_clocks(self):
        evidence = self.evidence(EnumeratedHistory(14000, missing_at=13640))
        self.assertFalse(evidence.confirmed(interface="eth0"))
        self.assertFalse(evidence.confirmed(interface="eth0", address="192.0.2.10"))

    def test_missing_enumeration_recovers_after_a_full_healthy_hour(self):
        for at, expected in ((14000, False), (14030, True)):
            with self.subTest(at=at):
                evidence = self.evidence(EnumeratedHistory(at, missing_at=10400), at=at)
                self.assertEqual(evidence.confirmed(interface="eth0"), expected)

    def test_overdue_trailing_enumeration_cannot_confirm_absence(self):
        evidence = self.evidence(
            EnumeratedHistory(14000, enumeration_gap=(13940, 14000))
        )
        self.assertFalse(evidence.confirmed(interface="eth0"))
        self.assertFalse(evidence.confirmed(interface="eth0", address="192.0.2.10"))
