from __future__ import annotations

import tomllib

import pytest
from pydantic import ValidationError

from feeder.config import (
    MASK,
    Config,
    dump_toml,
    load_config,
    masked_dict,
    save_config,
    update_config,
)


def test_defaults_and_env_override(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[bandcamp]\nidentity_token = "from-file"\n[subsonic]\npassword = "file-pass"\n'
    )
    monkeypatch.setenv("BANDCAMP_IDENTITY_TOKEN", "from-env")
    monkeypatch.setenv("SUBSONIC_PASSWORD", "env-pass")
    monkeypatch.setenv("FEEDER_DATABASE_PATH", str(tmp_path / "env.db"))
    config = load_config(path)
    assert config.bandcamp.identity_token == "from-env"
    assert config.subsonic.password == "env-pass"
    assert config.database.path == str(tmp_path / "env.db")


def test_masking_and_masked_update_keeps_secret(tmp_path):
    path = tmp_path / "config.toml"
    config = Config.model_validate(
        {"bandcamp": {"identity_token": "secret"}, "subsonic": {"password": "pw"}}
    )
    masked = masked_dict(config)
    assert masked["bandcamp"]["identity_token"] == MASK
    assert masked["subsonic"]["password"] == MASK
    updated = update_config(
        config,
        {"bandcamp": {"identity_token": MASK}, "mixtape": {"batch_size": 10}},
        path=path,
    )
    assert updated.bandcamp.identity_token == "secret"
    assert updated.mixtape.batch_size == 10
    assert tomllib.loads(path.read_text())["bandcamp"]["identity_token"] == "secret"


def test_toml_roundtrip(tmp_path):
    config = Config.model_validate(
        {
            "target_locations": [
                {"tier": "local_city", "city": "Berlin"},
                {"tier": "national", "country": "Germany"},
            ],
            "tag_weights": {"ambient": 2.0, "dub": 1.5},
        }
    )
    path = tmp_path / "config.toml"
    save_config(config, path)
    loaded = load_config(path)
    assert loaded.target_locations == config.target_locations
    assert loaded.tag_weights == config.tag_weights
    assert "[[target_locations]]" in path.read_text()


def test_invalid_location_rejected():
    with pytest.raises(ValidationError):
        Config.model_validate({"target_locations": [{"tier": "local_city"}]})
    with pytest.raises(ValidationError):
        Config.model_validate({"target_locations": [{"tier": "national"}]})


def test_duplicate_location_rejected():
    with pytest.raises(ValidationError):
        Config.model_validate(
            {
                "target_locations": [
                    {"tier": "local_city", "city": "Berlin"},
                    {"tier": "local_city", "city": "berlin"},
                ]
            }
        )


def test_dump_is_valid_toml():
    text = dump_toml({"a": {"b": True, "c": 1.5, "d": ["x"]}})
    assert tomllib.loads(text) == {"a": {"b": True, "c": 1.5, "d": ["x"]}}
