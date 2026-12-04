"""Say what caused the old "test stalled" issues instead of "a restart was requested".

Issues filed before 0057 kept their first wording: "That is a software problem in the monitor ... A restart of
this test was requested." It named no cause. For Video conference on Wi-Fi the cause was found and fixed on
2026-11-27 (a restarted video flow opened with a burst of full-size packets and the home Wi-Fi gateway dropped
the rest of the stream), and none has been filed since. Those issues now say so. Any other issue with the old
wording gets the plain wording used since 0057, which claims no cause.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0058_test_fault_cause"
down_revision: Union[str, None] = "0057_test_fault_issues"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# When the gentle video start (#244) was merged and deployed.
FIXED_AT = "2026-11-27 21:26:00+00"

VIDEO_CAUSE = (
    "The Video conference test on Wi-Fi got none of its packets back while the other tests on Wi-Fi kept "
    "measuring, so your network was fine. Cause, found and fixed on November 27, 2026: each time this test "
    "restarted, its first video frame went out as about 25 full-size packets back to back, and the home Wi-Fi "
    "gateway then dropped the rest of that stream. The test now spreads its first frame over a quarter of a "
    "second (Pi agent 0.8.22, Android agent 0.5.3). These results are left out of the KPI."
)
PLAIN = (
    "This test got none of its packets back while the other tests on the same link kept measuring, so the "
    "link itself was working. The fault was in this test (its sender on the agent or its receiver on the "
    "server), not in your network. The cause was not recorded. These results are left out of the KPI and the "
    "test was restarted."
)


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE issues
        SET summary = '{VIDEO_CAUSE}'
        WHERE root_cause_stage = 'software'
          AND title = 'Video conference test on Wi-Fi stalled (a test fault, not the network)'
          AND opened_at < '{FIXED_AT}'
        """
    )
    op.execute(
        f"""
        UPDATE issues
        SET summary = '{PLAIN}'
        WHERE root_cause_stage = 'software'
          AND summary LIKE 'This check reported no packets and no round trip%'
        """
    )


def downgrade() -> None:
    # The earlier wording is not restored: it named no cause and the new text is still true.
    pass
