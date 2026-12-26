"""Dirigentenstab: CloudStack identities, small agents, one application."""
import sys

# orjson 3.13.0 corrupts memory in dumps() (CVE-2026-111186, CVE-2026-120506) and confuses keys in loads()
# (CVE-2026-111182). NiceGUI requires the package but uses Python's json when it cannot import it. This has to run
# before the first import of nicegui. Remove it once requirements.lock holds a fixed orjson.
sys.modules['orjson'] = None
