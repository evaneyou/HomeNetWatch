"""Rate an attack on someone else's access point as info in the unified log."""

import importlib.util
from pathlib import Path
from typing import Sequence, Union

from alembic import op

revision: str = "0059_airwave_alert_own_network"
down_revision: Union[str, None] = "0058_test_fault_cause"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The view is long and only its airwave part changes, so start from the text that
# 0044 created (no migration since has touched the view) and swap two pieces of it.
_spec = importlib.util.spec_from_file_location(
    "hnw_0044_software_impact", Path(__file__).with_name("0044_software_impact.py")
)
_previous = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_previous)
PREVIOUS_SQL: str = _previous.VIEW_SQL

_OLD_CASE = """    CASE
        WHEN upper(a.alert_type) IN ('DEAUTHFLOOD','DISCONFLOOD','AUTHFLOOD','APSPOOF','EVILTWIN','BSSIDSPOOF','BSSTIMESTAMP','CRYPTODROP','KARMA','AIRJACK','WPSBRUTE') THEN 'critical'
"""
# Same list as _TARGETED_ALERTS in app/api/rf_routes.py: attacks on the access point named.
# With no trusted ap_inventory row for that access point it is somebody else's network.
_NEW_CASE = """    CASE
        WHEN upper(a.alert_type) IN ('DEAUTHFLOOD','DISCONFLOOD','AUTHFLOOD','BSSIDSPOOF','BSSTIMESTAMP','CRYPTODROP','WPSBRUTE','WPA3DOWNGRADE')
             AND a.bssid <> '' AND own.id IS NULL THEN 'info'
        WHEN upper(a.alert_type) IN ('DEAUTHFLOOD','DISCONFLOOD','AUTHFLOOD','APSPOOF','EVILTWIN','BSSIDSPOOF','BSSTIMESTAMP','CRYPTODROP','KARMA','AIRJACK','WPSBRUTE') THEN 'critical'
"""
_OLD_FROM = """FROM rf_alerts a
JOIN monitors m ON m.id = a.monitor_id
"""
_NEW_FROM = """FROM rf_alerts a
JOIN monitors m ON m.id = a.monitor_id
LEFT JOIN ap_inventory own ON own.monitor_id = a.monitor_id AND own.bssid = lower(a.bssid) AND own.trusted
"""

if PREVIOUS_SQL.count(_OLD_CASE) != 1 or PREVIOUS_SQL.count(_OLD_FROM) != 1:
    raise RuntimeError("v_unified_events in 0044 is not the text this migration expects")

VIEW_SQL = PREVIOUS_SQL.replace(_OLD_CASE, _NEW_CASE).replace(_OLD_FROM, _NEW_FROM)


def upgrade() -> None:
    op.execute(VIEW_SQL)


def downgrade() -> None:
    op.execute(PREVIOUS_SQL)
