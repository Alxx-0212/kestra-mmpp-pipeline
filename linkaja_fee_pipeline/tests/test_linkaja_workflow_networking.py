import re
import unittest
from pathlib import Path


WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "linkaja_fee_pipeline.yml"
)


def _task_block(source: str, task_id: str) -> str:
    lines = source.splitlines()
    start = None
    task_indent = None
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped == f"- id: {task_id}":
            start = index
            task_indent = len(line) - len(stripped)
            break
    if start is None or task_indent is None:
        raise AssertionError(f"Task {task_id!r} was not found")

    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if stripped.startswith("- id: ") and indent <= task_indent:
            end = index
            break
    return "\n".join(lines[start:end])


class LinkAjaWorkflowNetworkingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW_PATH.read_text(encoding="utf-8")

    def test_database_persistence_uses_compose_network_for_postgres_dns(self):
        self.assertRegex(
            self.source,
            r'(?m)^\s+linkaja_database_network:\s*["\']'
            r'kestra-mmpp-local-20261020_mmpp-finance-network["\']\s*$',
        )
        task = _task_block(self.source, "persist_and_summarize_linkaja")
        self.assertRegex(
            task,
            r'(?m)^\s+networkMode:\s*["\']'
            r'\{\{ vars\.linkaja_database_network \}\}["\']\s*$',
        )

    def test_google_sheets_task_keeps_host_network(self):
        task = _task_block(self.source, "write_linkaja_daily_sheets")
        self.assertRegex(task, r"(?m)^\s+networkMode:\s*host\s*$")


if __name__ == "__main__":
    unittest.main()
