import os
import tempfile

os.environ.setdefault("SG_DATA_DIR", tempfile.mkdtemp(prefix="sgtest-"))
os.environ.setdefault("SG_ALLOW_OPEN_ADMIN", "1")   # the suite exercises the API without logging in; the fail-closed path has its own test
os.environ.setdefault("SG_CODEX_VERSION_CHECK", "off")   # no test may reach GitHub; the lookup has its own tests with a fake fetch
