import os
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_installer_config_strips_carriage_returns(tmp_path):
    """CRLF artefacts from pasted secrets must never reach config.toml."""
    env = {
        **os.environ,
        "ROOT_DIR": str(ROOT),
        "TEST_DATA_DIR": str(tmp_path),
    }
    script = r"""
set -euo pipefail
source "$ROOT_DIR/lib/common.sh"
source "$ROOT_DIR/lib/stages.sh"

MODE=container
DATA_DIR="$TEST_DATA_DIR"
CONFIG_PATH="$TEST_DATA_DIR/config.toml"
HOST=0.0.0.0
PORT=8000
FAKE_UPSTREAM=no
IDENTITY_TOKEN=$'tok\r'
SUBSONIC_USER=feeder
SUBSONIC_PASSWORD=$'pw\r'
CITY=$'Berlin\r'
COUNTRY=$'Germany\r'

stage_config >/dev/null 2>&1
"""
    subprocess.run(["bash", "-c", script], env=env, check=True)

    raw = (tmp_path / "config.toml").read_bytes()
    assert b"\r" not in raw

    config = tomllib.loads(raw.decode())
    assert config["bandcamp"]["identity_token"] == "tok"
    assert config["subsonic"]["password"] == "pw"
    assert config["target_locations"] == [
        {"tier": "local_city", "city": "Berlin"},
        {"tier": "national", "country": "Germany"},
    ]
