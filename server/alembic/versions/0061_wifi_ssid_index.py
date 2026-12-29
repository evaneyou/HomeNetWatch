"""Index the network name of Wi-Fi scans, so the names to hide from guests are found without reading the table."""

from typing import Sequence, Union

from alembic import op

revision: str = "0061_wifi_ssid_index"
down_revision: Union[str, None] = "0060_airwave_alert_own_network"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_wifi_observations_ssid", "wifi_observations", ["ssid"])


def downgrade() -> None:
    op.drop_index("ix_wifi_observations_ssid", table_name="wifi_observations")
