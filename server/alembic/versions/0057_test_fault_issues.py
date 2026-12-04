"""Clear the brief "stopped in the monitor" issues and give the rest the new title.

Before this release one empty 10-second report opened a "stopped in the monitor" issue and the next good
report resolved it, so the Issues list and Home's Lately card filled with blips. A test fault is now filed
only when the test has received nothing for a minute while the other tests on the link kept working.
Resolved ones that lasted under a minute would not be filed now, so they are removed. The rest are
renamed to "<test> test on <link> stalled (a test fault, not the network)".
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0057_test_fault_issues"
down_revision: Union[str, None] = "0056_cloudflare_speed"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM issues
        WHERE root_cause_stage = 'software'
          AND title LIKE '% stopped in the monitor'
          AND status = 'resolved'
          AND resolved_at IS NOT NULL
          AND resolved_at - opened_at < interval '60 seconds'
        """
    )
    op.execute(
        r"""
        UPDATE issues
        SET title = regexp_replace(title, ' on (.+) stopped in the monitor$', ' test on \1 stalled (a test fault, not the network)')
        WHERE root_cause_stage = 'software'
          AND title LIKE '% stopped in the monitor'
        """
    )


def downgrade() -> None:
    op.execute(
        r"""
        UPDATE issues
        SET title = regexp_replace(title, ' test on (.+) stalled \(a test fault, not the network\)$', ' on \1 stopped in the monitor')
        WHERE root_cause_stage = 'software'
          AND title LIKE '% stalled (a test fault, not the network)'
        """
    )
