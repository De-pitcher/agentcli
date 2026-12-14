from pathlib import Path

import pytest

from agentcli.config import DEFAULT_MODEL, Config, ConfigError, init_config, load_config


def test_defaults_when_no_file(tmp_path, monkeypatch):

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTCLI_CONFIG", raising=False)
    cfg = load_config(tmp_path / "does_not_exist.toml")
    assert cfg.openrouter.default_model == DEFAULT_MODEL
    assert cfg.app.history_turns == 20


def test_init_config_writes_file(tmp_path):
    path = tmp_path / "config.toml"
    result, written = init_config(path)
    assert result == path
    assert written is True
    assert path.exists()
    assert "openrouter" in path.read_text()


def test_init_config_no_overwrite_by_default(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("# custom, do not clobber")
    result, written = init_config(path)
    assert result == path
    assert written is False
    assert path.read_text() == "# custom, do not clobber"


def test_load_config_reads_overrides(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[openrouter]\ndefault_model = "some/other-model:free"\n[app]\nhistory_turns = 5\n'
    )
    cfg = load_config(path)
    assert cfg.openrouter.default_model == "some/other-model:free"
    assert cfg.app.history_turns == 5


def test_load_config_invalid_type_raises_config_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[routing]\nmax_fallbacks = "two"\n')
    import pytest

    from agentcli.config import ConfigError

    with pytest.raises(ConfigError, match="Invalid value for 'max_fallbacks'"):
        load_config(path)


def test_api_key_reads_from_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test123")
    cfg = Config()
    assert cfg.openrouter.api_key == "sk-or-test123"


def test_api_key_none_when_unset(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = Config()
    assert cfg.openrouter.api_key is None


def test_load_config_subagents_defaults(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    cfg = load_config(path)
    assert cfg.subagents.enabled is True
    assert cfg.subagents.max_concurrent == 5
    assert cfg.subagents.idle_timeout_seconds == 300.0


def test_load_config_subagents_custom_and_models(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        """
[subagents]
enabled = false
max_concurrent = 2
idle_timeout_seconds = 60.0
default_timeout_seconds = 15.0
max_output_bytes = 500000

[[subagents.models]]
id = "custom-agent"
command = "python"
args = ["-m", "custom"]
timeout_seconds = 20.0
env = { FOO = "bar" }

[[subagents.models]]
command = "missing_id"
"""
    )
    cfg = load_config(path)
    assert cfg.subagents.enabled is False
    assert cfg.subagents.max_concurrent == 2
    assert cfg.subagents.idle_timeout_seconds == 60.0
    assert cfg.subagents.default_timeout_seconds == 15.0
    assert cfg.subagents.max_output_bytes == 500000
    assert len(cfg.subagents.models) == 1
    assert cfg.subagents.models[0].id == "custom-agent"
    assert cfg.subagents.models[0].env == {"FOO": "bar"}


def test_load_config_memory_phase6_defaults_and_validation(tmp_path):
    import pytest

    from agentcli.config import ConfigError

    # Test defaults
    cfg = load_config(tmp_path / "empty.toml")
    assert cfg.memory.budget_ratio == 0.75
    assert cfg.memory.max_cache_entries == 256
    assert cfg.memory.max_cache_bytes == 10485760

    # Test custom valid overrides
    path = tmp_path / "valid_mem.toml"
    path.write_text(
        """
[memory]
budget_ratio = 0.5
max_cache_entries = 100
max_cache_bytes = 5242880
"""
    )
    custom_cfg = load_config(path)
    assert custom_cfg.memory.budget_ratio == 0.5
    assert custom_cfg.memory.max_cache_entries == 100
    assert custom_cfg.memory.max_cache_bytes == 5242880

    # Test invalid budget_ratio (< 0.1)
    bad_ratio = tmp_path / "bad_ratio.toml"
    bad_ratio.write_text("[memory]\nbudget_ratio = 0.05\n")
    with pytest.raises(ConfigError, match="memory.budget_ratio.*must be between 0.1 and 1.0"):
        load_config(bad_ratio)

    # Test invalid max_cache_entries (< 1)
    bad_entries = tmp_path / "bad_entries.toml"
    bad_entries.write_text("[memory]\nmax_cache_entries = 0\n")
    with pytest.raises(ConfigError, match="memory.max_cache_entries.*must be >= 1"):
        load_config(bad_entries)

    # Test invalid max_cache_bytes (< 1024)
    bad_bytes = tmp_path / "bad_bytes.toml"
    bad_bytes.write_text("[memory]\nmax_cache_bytes = 500\n")
    with pytest.raises(ConfigError, match="memory.max_cache_bytes.*must be >= 1024"):
        load_config(bad_bytes)


def test_load_config_presets(tmp_path):
    # Test coding preset overrides
    cfg_coding = load_config(tmp_path / "empty.toml", preset="coding")
    assert cfg_coding.agent_loop.enabled is True
    assert cfg_coding.app.history_turns == 30

    # Test minimal preset overrides
    cfg_minimal = load_config(tmp_path / "empty.toml", preset="minimal")
    assert cfg_minimal.agent_loop.enabled is False
    assert cfg_minimal.memory.enabled is False

    # Test unknown preset raises ConfigError
    with pytest.raises(ConfigError, match="Unknown preset 'invalid_preset'"):
        load_config(tmp_path / "empty.toml", preset="invalid_preset")

    # Test preset overrides existing file settings
    custom_toml = tmp_path / "custom.toml"
    custom_toml.write_text("[agent_loop]\nenabled = false\n[app]\nhistory_turns = 10\n")
    cfg_override = load_config(custom_toml, preset="coding")
    assert cfg_override.agent_loop.enabled is True
    assert cfg_override.app.history_turns == 30


def test_app_config_plugins_and_agents_md(tmp_path):
    path = tmp_path / "app_plugins.toml"
    path.write_text(
        """
[app]
load_agents_md = false
plugins = ["plugins/custom.py"]
"""
    )
    cfg = load_config(path)
    assert cfg.app.load_agents_md is False
    assert cfg.app.plugins == ["plugins/custom.py"]


def _config_from_toml(tmp_path: Path, content: str, preset: str | None = None) -> Config:
    path = tmp_path / "loop.toml"
    path.write_text(content, encoding="utf-8")
    return load_config(path, preset=preset)


@pytest.mark.parametrize("content", [None, "", "[agent_loop]\n"])
def test_loaded_agent_loop_defaults(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "loop.toml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    loop = load_config(path).agent_loop
    assert loop.enabled is False
    assert loop.max_iterations == 5
    assert loop.reflection_enabled is True
    assert loop.plan_model_override == ""
    assert loop.reflect_model_override == ""


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("1", 1),
        ("7", 7),
        ('" 8 "', 8),
        ("true", 1),
        ("8.9", 8),
        ("1.0", 1),
        ("1000000000000", 1000000000000),
    ],
)
def test_agent_loop_iteration_coercion(tmp_path: Path, literal: str, expected: int) -> None:
    loop = _config_from_toml(tmp_path, f"[agent_loop]\nmax_iterations = {literal}\n").agent_loop
    assert loop.max_iterations == expected
    assert type(loop.max_iterations) is int


@pytest.mark.parametrize(
    ("preset", "disk_value", "expected"),
    [
        ("coding", "2", 8),
        ("coding", '"invalid"', 8),
        ("chat", "19", 19),
        ("minimal", "19", 19),
        ("chat", None, 5),
        ("minimal", None, 5),
    ],
)
def test_agent_loop_preset_iteration_precedence(
    tmp_path: Path, preset: str, disk_value: str | None, expected: int
) -> None:
    content = "[agent_loop]\nenabled = false\nreflection_enabled = false\n"
    if disk_value is not None:
        content += f"max_iterations = {disk_value}\n"
    loop = _config_from_toml(tmp_path, content, preset=preset).agent_loop
    assert loop.max_iterations == expected
    assert loop.enabled is (preset == "coding")
    assert loop.reflection_enabled is False


@pytest.mark.parametrize(
    ("literal", "detail"),
    [
        ("0", "must be >= 1, got 0"),
        ("-2", "must be >= 1, got -2"),
        ("false", "must be >= 1, got 0"),
        ("0.9", "must be >= 1, got 0"),
        ("-0.9", "must be >= 1, got 0"),
        ('"two"', "expected an integer, got 'two'"),
        ("[]", "expected an integer, got '[]'"),
        ("[1, 2]", "expected an integer, got '[1, 2]'"),
    ],
)
def test_agent_loop_invalid_iterations_exact_error(
    tmp_path: Path, literal: str, detail: str
) -> None:
    with pytest.raises(ConfigError) as error:
        _config_from_toml(tmp_path, f"[agent_loop]\nmax_iterations = {literal}\n")
    assert type(error.value) is ConfigError
    assert str(error.value) == f"Invalid value for 'agent_loop.max_iterations': {detail}"


@pytest.mark.parametrize(("literal", "kind"), [("1", "int"), ('"wrong"', "str"), ("[]", "list")])
def test_agent_loop_wrong_section_type(tmp_path: Path, literal: str, kind: str) -> None:
    # Preserve the existing uncaught AttributeError at this legacy boundary.
    with pytest.raises(AttributeError) as error:
        _config_from_toml(tmp_path, f"agent_loop = {literal}\n")
    assert type(error.value) is AttributeError
    assert str(error.value) == f"'{kind}' object has no attribute 'get'"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            (
                '[routing]\nbudget_tier = "unknown"\n[agent_loop]\nmax_iterations = 0\n'
                "[memory]\nretention_days = -1\n"
            ),
            (
                "Invalid value for 'routing.budget_tier': expected one of "
                "['low', 'medium', 'high'], got 'unknown'"
            ),
        ),
        (
            "[agent_loop]\nmax_iterations = 0\n[memory]\nretention_days = -1\n",
            "Invalid value for 'agent_loop.max_iterations': must be >= 1, got 0",
        ),
        (
            (
                '[routing]\nmax_fallbacks = "two"\n[agent_loop]\nmax_iterations = 1\n'
                "[memory]\nretention_days = -1\n"
            ),
            "Invalid value for 'memory.retention_days': must be >= 0, got -1",
        ),
        (
            '[routing]\nmax_fallbacks = "two"\n[agent_loop]\nmax_iterations = 0\n',
            "Invalid value for 'agent_loop.max_iterations': must be >= 1, got 0",
        ),
    ],
)
def test_agent_loop_validation_precedence(tmp_path: Path, content: str, expected: str) -> None:
    with pytest.raises(ConfigError) as error:
        _config_from_toml(tmp_path, content)
    assert type(error.value) is ConfigError
    assert str(error.value) == expected
