#!/usr/bin/env python3
"""Tests for the portable bridge configuration (bridge/dsh_env.py).

They prove the three contract points that make the bridge portable without
changing behaviour on the original host:

  (1) no `.env` and no environment variables => the historical defaults
  (2) a `.env` pointing at alternate temp paths/port is honoured
  (3) a real environment variable overrides the `.env` value

Plus the parser and discovery rules the contract fixes: `#` comments, blank
lines, optional quotes, `~/` and `$HOME` expansion, no other expansion and no
execution, `$DSH_ENV_FILE`, component-level then parent-level `.env`.

Run: python3 -m unittest discover -s bridge/test -v
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE))
import dsh_env  # noqa: E402


def clean_env(**overrides):
    """A process environment with no DSH_* variable and a known HOME."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DSH_")
    }
    env.update(overrides)
    return env


class DefaultsTest(unittest.TestCase):
    """(1) No configuration at all must reproduce the historical defaults."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        self.script_dir = Path(self.temp.name) / "bridge"
        self.script_dir.mkdir()

    def load(self):
        return dsh_env.load_settings(
            self.script_dir, environ=clean_env(HOME=str(self.home))
        )

    def test_no_env_file_and_no_variables_use_historical_defaults(self):
        settings = self.load()
        self.assertIsNone(settings.env_file)
        self.assertEqual(settings.base_url, "http://127.0.0.1:3080")
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 3080)
        self.assertEqual(settings.netloc, "127.0.0.1:3080")
        self.assertEqual(settings.bridge_home, self.script_dir)
        self.assertEqual(
            settings.last_url_file, self.script_dir / "last-url.txt"
        )
        self.assertEqual(
            settings.token_logs,
            [str(self.home / "dsh-web-last.log"), str(self.home / "dsh-web.log")],
        )
        self.assertEqual(settings.approvals_dir, self.script_dir / "approvals")
        self.assertEqual(settings.questions_dir, self.script_dir / "questions")
        self.assertEqual(
            settings.notifications_dir, self.script_dir / "notifications"
        )
        self.assertEqual(settings.runs_dir, self.script_dir / "runs")
        self.assertEqual(
            settings.registry_file, self.script_dir / "session-registry.json"
        )

    def test_defaults_reported_for_the_real_bridge_directory(self):
        """The checked-in bridge resolves to the same defaults on any machine.

        The checkout itself may carry a repo-root `.env` (written by
        `setup.sh --apply`), so ambient discovery is pinned at an empty file to
        assert the *built-in* defaults rather than this machine's values.
        """
        home = Path(self.temp.name) / "another-home"
        home.mkdir()
        settings = dsh_env.load_settings(
            BRIDGE,
            environ=clean_env(HOME=str(home), DSH_ENV_FILE=os.devnull),
        )
        self.assertEqual(settings.base_url, "http://127.0.0.1:3080")
        self.assertEqual(settings.bridge_home, BRIDGE.resolve())
        self.assertEqual(settings.runs_dir, BRIDGE.resolve() / "runs")
        self.assertEqual(
            settings.token_logs,
            [str(home / "dsh-web-last.log"), str(home / "dsh-web.log")],
        )

    def test_historical_layout_reproduces_the_old_hardcoded_paths(self):
        """Deployed at $HOME/DSH/muse-bridge, the defaults ARE the old literals.

        This is the behaviour-equivalence guarantee: on the original PC the
        bridge previously hardcoded <home>/DSH/muse-bridge, <home>/dsh-web*.log
        and 127.0.0.1:3080; with no .env and no variables it resolves to those
        exact values again.
        """
        deployed = (self.home / "DSH" / "muse-bridge").resolve()
        deployed.mkdir(parents=True)
        settings = dsh_env.load_settings(
            deployed, environ=clean_env(HOME=str(self.home))
        )
        self.assertEqual(settings.base_url, "http://127.0.0.1:3080")
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 3080)
        self.assertEqual(settings.bridge_home, deployed)
        self.assertEqual(settings.last_url_file, deployed / "last-url.txt")
        self.assertEqual(
            [str(path) for path in settings.token_logs],
            [str(self.home / "dsh-web-last.log"), str(self.home / "dsh-web.log")],
        )
        self.assertEqual(settings.approvals_dir, deployed / "approvals")
        self.assertEqual(settings.questions_dir, deployed / "questions")
        self.assertEqual(settings.notifications_dir, deployed / "notifications")
        self.assertEqual(settings.runs_dir, deployed / "runs")
        self.assertEqual(
            settings.registry_file, deployed / "session-registry.json"
        )


class EnvFileTest(unittest.TestCase):
    """(2) A `.env` with alternate paths/port is honoured."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.script_dir = root / "bridge"
        self.script_dir.mkdir()
        self.alt = root / "alt"
        self.alt.mkdir()
        (self.alt / "runs").mkdir()

    def write_env(self, body, directory=None):
        target = (directory or self.script_dir) / ".env"
        target.write_text(textwrap.dedent(body), encoding="utf-8")
        return target

    def load(self, **extra):
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        return dsh_env.load_settings(self.script_dir, environ=environ)

    def test_alternate_port_and_paths_are_honoured(self):
        self.write_env(
            f"""\
            # alternate host runtime
            DSH_PORT=4999
            DSH_BRIDGE_HOME={self.alt}
            DSH_APPROVALS_DIR={self.alt}/decisions
            DSH_RUNS_DIR={self.alt}/runs
            DSH_TOKEN_LOGS={self.alt}/one.log:{self.alt}/two.log
            DSH_LAST_URL_FILE={self.alt}/token.txt
            DSH_REGISTRY_FILE={self.alt}/registry.json
            """
        )
        settings = self.load()
        self.assertEqual(settings.env_file, self.script_dir / ".env")
        self.assertEqual(settings.env_file_source, "component")
        self.assertEqual(settings.base_url, "http://127.0.0.1:4999")
        self.assertEqual(settings.port, 4999)
        self.assertEqual(settings.bridge_home, self.alt)
        self.assertEqual(settings.approvals_dir, self.alt / "decisions")
        self.assertEqual(settings.runs_dir, self.alt / "runs")
        self.assertEqual(
            settings.token_logs, [str(self.alt / "one.log"), str(self.alt / "two.log")]
        )
        self.assertEqual(settings.last_url_file, self.alt / "token.txt")
        self.assertEqual(settings.registry_file, self.alt / "registry.json")
        # Unset path variables still derive from the bridge home.
        self.assertEqual(settings.questions_dir, self.alt / "questions")
        self.assertEqual(settings.notifications_dir, self.alt / "notifications")

    def test_base_url_wins_over_host_and_port(self):
        self.write_env(
            """\
            DSH_HOST=10.0.0.5
            DSH_PORT=4999
            DSH_BASE_URL=https://runtime.example:8443/
            """
        )
        settings = self.load()
        self.assertEqual(settings.base_url, "https://runtime.example:8443")
        self.assertEqual(settings.host, "runtime.example")
        self.assertEqual(settings.port, 8443)
        self.assertEqual(settings.scheme, "https")
        self.assertEqual(settings.netloc, "runtime.example:8443")

    def test_explicit_env_file_override(self):
        elsewhere = Path(self.temp.name) / "elsewhere.env"
        elsewhere.write_text("DSH_PORT=5100\n", encoding="utf-8")
        self.write_env("DSH_PORT=4999\n")
        settings = self.load(DSH_ENV_FILE=str(elsewhere))
        self.assertEqual(settings.env_file, elsewhere)
        self.assertEqual(settings.env_file_source, "DSH_ENV_FILE")
        self.assertEqual(settings.port, 5100)

    def test_repo_root_env_file_is_found_from_a_component_directory(self):
        root = self.script_dir.parent
        (root / ".env").write_text("DSH_PORT=5200\n", encoding="utf-8")
        settings = self.load()
        self.assertEqual(settings.env_file, root / ".env")
        self.assertEqual(settings.env_file_source, "parent")
        self.assertEqual(settings.port, 5200)

    def test_component_env_wins_over_repo_root_env(self):
        root = self.script_dir.parent
        (root / ".env").write_text("DSH_PORT=5200\n", encoding="utf-8")
        self.write_env("DSH_PORT=5300\n")
        settings = self.load()
        self.assertEqual(settings.env_file, self.script_dir / ".env")
        self.assertEqual(settings.port, 5300)


class PrecedenceTest(unittest.TestCase):
    """(3) A real environment variable overrides the `.env` value."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.script_dir = root / "bridge"
        self.script_dir.mkdir()
        (self.script_dir / ".env").write_text(
            "DSH_PORT=4999\nDSH_BRIDGE_HOME=/from/env/file\nDSH_HOST=file-host\n",
            encoding="utf-8",
        )

    def load(self, **extra):
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        return dsh_env.load_settings(self.script_dir, environ=environ)

    def test_real_variable_beats_env_file(self):
        settings = self.load(DSH_PORT="6001", DSH_BRIDGE_HOME="/from/real/env")
        self.assertEqual(settings.port, 6001)
        self.assertEqual(settings.base_url, "http://file-host:6001")
        self.assertEqual(settings.bridge_home, Path("/from/real/env"))
        self.assertEqual(settings.runs_dir, Path("/from/real/env/runs"))

    def test_empty_real_variable_falls_through_to_env_file(self):
        settings = self.load(DSH_PORT="")
        self.assertEqual(settings.port, 4999)

    def test_empty_env_file_value_falls_through_to_default(self):
        (self.script_dir / ".env").write_text("DSH_PORT=\n", encoding="utf-8")
        settings = self.load()
        self.assertEqual(settings.port, 3080)

    def test_invalid_port_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load(DSH_PORT="not-a-port")
        with self.assertRaises(ValueError):
            self.load(DSH_PORT="70000")


class ParserTest(unittest.TestCase):
    """The `.env` grammar: comments, blanks, quotes, ~ and $HOME only."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        self.path = Path(self.temp.name) / "test.env"

    def parse(self, body):
        self.path.write_text(body, encoding="utf-8")
        return dsh_env.parse_env_file(self.path, home=self.home)

    def test_comments_blank_lines_and_quotes(self):
        values = self.parse(
            "# a comment\n"
            "\n"
            "PLAIN=value\n"
            "SINGLE='quoted value'\n"
            'DOUBLE="double quoted"\n'
            "SPACED =  padded  \n"
            "  # indented comment\n"
            "MALFORMED_LINE\n"
            "1INVALID=x\n"
        )
        self.assertEqual(values["PLAIN"], "value")
        self.assertEqual(values["SINGLE"], "quoted value")
        self.assertEqual(values["DOUBLE"], "double quoted")
        self.assertEqual(values["SPACED"], "padded")
        self.assertNotIn("MALFORMED_LINE", values)
        self.assertNotIn("1INVALID", values)

    def test_home_expansion_only(self):
        values = self.parse(
            f"HOME_REF=$HOME/dsh-web.log\n"
            f"HOME_BRACE=${{HOME}}/runs\n"
            f"TILDE=~/DSH/muse-bridge\n"
            "OTHER=$PATH/bin\n"
            "NO_EXPAND=~/x/$UNSET_VALUE\n"
        )
        self.assertEqual(values["HOME_REF"], str(self.home) + "/dsh-web.log")
        self.assertEqual(values["HOME_BRACE"], str(self.home) + "/runs")
        self.assertEqual(values["TILDE"], str(self.home) + "/DSH/muse-bridge")
        self.assertEqual(values["OTHER"], "$PATH/bin")
        self.assertEqual(values["NO_EXPAND"], str(self.home) + "/x/$UNSET_VALUE")

    def test_file_is_never_executed(self):
        marker = Path(self.temp.name) / "executed"
        values = self.parse(f"TOUCHED=$(touch {marker})\n")
        self.assertFalse(marker.exists())
        self.assertEqual(values["TOUCHED"], "$(touch " + str(marker) + ")")

    def test_missing_file_parses_empty(self):
        self.assertEqual(dsh_env.parse_env_file(self.path, home=self.home), {})


class ShellHelperTest(unittest.TestCase):
    """`dsh_env.sh` must agree with the Python loader on defaults/precedence."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def shell_values(self, component, env_body=None, **extra):
        if env_body is not None:
            (component / ".env").write_text(env_body, encoding="utf-8")
        script = textwrap.dedent(
            """
            . "$1/dsh_env.sh"
            dsh_env_init "$2" 1
            printf 'PORT=%s\n' "$(dsh_env_get DSH_PORT)"
            printf 'BRIDGE=%s\n' "$(dsh_env_bridge_home "$2")"
            printf 'RUNS=%s\n' "$(dsh_env_bridge_path DSH_RUNS_DIR runs "$2")"
            """
        )
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        completed = subprocess.run(
            ["sh", "-c", script, "sh", str(BRIDGE), str(component)],
            capture_output=True,
            text=True,
            env=environ,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return dict(
            line.split("=", 1) for line in completed.stdout.strip().splitlines()
        )

    def test_shell_defaults_match_python_defaults(self):
        component = self.root / "plain-bridge"
        component.mkdir()
        values = self.shell_values(component)
        self.assertEqual(values["PORT"], "")
        self.assertEqual(values["BRIDGE"], str(component))
        self.assertEqual(values["RUNS"], str(component) + "/runs")

    def test_shell_env_file_is_honoured(self):
        component = self.root / "with-env"
        component.mkdir()
        values = self.shell_values(
            component, "DSH_PORT=4999\nDSH_BRIDGE_HOME=" + str(self.root / "alt") + "\n"
        )
        self.assertEqual(values["PORT"], "4999")
        self.assertEqual(values["BRIDGE"], str(self.root / "alt"))
        self.assertEqual(values["RUNS"], str(self.root / "alt") + "/runs")

    def test_shell_real_variable_beats_env_file(self):
        component = self.root / "env-wins"
        component.mkdir()
        values = self.shell_values(
            component, "DSH_PORT=4999\n", DSH_PORT="6001"
        )
        self.assertEqual(values["PORT"], "6001")

    def test_shell_expands_tilde_and_home(self):
        component = self.root / "expand"
        component.mkdir()
        values = self.shell_values(
            component, "DSH_BRIDGE_HOME=$HOME/bridge\nDSH_RUNS_DIR=~/runs\n"
        )
        self.assertEqual(values["BRIDGE"], str(self.home) + "/bridge")
        self.assertEqual(values["RUNS"], str(self.home) + "/runs")

    def test_shell_does_not_override_existing_variable_from_file(self):
        component = self.root / "no-clobber"
        component.mkdir()
        values = self.shell_values(
            component, "DSH_BRIDGE_HOME=/from/file\n", DSH_BRIDGE_HOME="/from/env"
        )
        self.assertEqual(values["BRIDGE"], "/from/env")


if __name__ == "__main__":
    unittest.main(verbosity=2)
