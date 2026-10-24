"""
File: test_kiosk_deploy.py
Description: Hardware-free checks on the Raspberry Pi kiosk deploy artifacts:
             strict LF line endings, and the Chromium/GNOME-keyring suppression
             that keeps the "Unlock Login Keyring" password dialog off the kiosk
             screen (deploy/kiosk/start-kiosk.sh, deploy/install/install.sh,
             deploy/install/update.sh).
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_kiosk_deploy.py -v
       The execution test shells out to a real POSIX bash. On Windows it prefers
       Git's bash.exe (resolved from the installed git, then C:\\Program Files\\Git)
       and never the System32\\bash.exe WSL stub; the suite skips when no working
       bash is installed.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = REPO_ROOT / "deploy"
KIOSK_SCRIPT = DEPLOY / "kiosk" / "start-kiosk.sh"
KIOSK_DESKTOP = DEPLOY / "kiosk" / "smart-locker-kiosk.desktop"
INSTALL_SCRIPT = DEPLOY / "install" / "install.sh"
UPDATE_SCRIPT = DEPLOY / "install" / "update.sh"
SUDOERS_SCRIPT = DEPLOY / "install" / "apply-sudoers.sh"

# The three gnome-keyring autostart components the kiosk hides.
KEYRING_DESKTOPS = (
    "gnome-keyring-pkcs11.desktop",
    "gnome-keyring-secrets.desktop",
    "gnome-keyring-ssh.desktop",
)


def _text(path: Path) -> str:
    """Read a deploy artifact as UTF-8 text."""
    return path.read_text(encoding="utf-8")


def _is_wsl_stub(candidate: str) -> bool:
    """Return True for the System32/WindowsApps bash.exe WSL stubs."""
    lowered = candidate.replace("/", "\\").lower()
    return "\\windows\\system32\\bash.exe" in lowered or "windowsapps" in lowered


@lru_cache(maxsize=1)
def _find_bash() -> str:
    """Return a bash interpreter that actually runs, or skip the test.

    The WSL stub at ``C:\\Windows\\System32\\bash.exe`` also answers
    ``bash --version``, but it runs a Linux VM with a different filesystem view,
    so on Windows only Git's ``bash.exe`` is considered.

    Returns:
        Absolute path to a bash binary whose ``--version`` exits 0.

    Raises:
        pytest.skip.Exception: When no working bash interpreter is installed.
    """
    candidates: list[str] = []
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            git_root = Path(git).resolve().parents[1]
            candidates.append(str(git_root / "bin" / "bash.exe"))
            candidates.append(str(git_root / "usr" / "bin" / "bash.exe"))
        candidates.extend(
            [
                r"C:\Program Files\Git\bin\bash.exe",
                r"C:\Program Files (x86)\Git\bin\bash.exe",
                r"C:\Program Files\Git\usr\bin\bash.exe",
            ]
        )
    else:
        found = shutil.which("bash")
        if found:
            candidates.append(found)

    for candidate in candidates:
        if os.name == "nt" and _is_wsl_stub(candidate):
            continue
        if not Path(candidate).is_file():
            continue
        try:
            probe = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0 and b"bash" in probe.stdout.lower():
            return candidate
    pytest.skip("no working bash interpreter found (install Git for Windows or bash)")


def _shell_path(path: Path, bash: str) -> str:
    """Return ``path`` in the form the given bash understands.

    Git's bash on Windows works with MSYS paths (``/c/Users/...``). A native
    ``C:/Users/...`` entry inside ``PATH`` would split on its drive-letter colon,
    so ``cygpath`` (shipped next to that bash) converts when available.

    Args:
        path: Local filesystem path.
        bash: Bash binary returned by :func:`_find_bash`.

    Returns:
        A path string usable for argv, environment values, and shell redirections.
    """
    native = str(path).replace("\\", "/")
    if os.name != "nt":
        return native
    cygpath = Path(bash).resolve().parent.parent / "usr" / "bin" / "cygpath.exe"
    if cygpath.is_file():
        probe = subprocess.run(
            [str(cygpath), "-u", str(path)], capture_output=True, timeout=60, check=False
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return probe.stdout.decode("utf-8", "replace").strip()
    return native


def _write_stub(directory: Path, name: str, body: str) -> None:
    """Write an executable POSIX shell stub named ``name`` into ``directory``."""
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class TestLineEndings:
    """Every deploy artifact exercised by the kiosk must stay strict LF."""

    @pytest.mark.parametrize(
        "artifact",
        [KIOSK_SCRIPT, KIOSK_DESKTOP, INSTALL_SCRIPT, UPDATE_SCRIPT],
        ids=["start-kiosk.sh", "smart-locker-kiosk.desktop", "install.sh", "update.sh"],
    )
    def test_no_crlf(self, artifact: Path) -> None:
        """A stray CRLF breaks bash/systemd/XDG autostart on the Pi."""
        raw = artifact.read_bytes()
        assert b"\r\n" not in raw
        assert raw.endswith(b"\n")


class TestStartKioskKeyring:
    """start-kiosk.sh must neutralize the keyring before launching Chromium."""

    def test_unsets_and_blanks_keyring_environment(self) -> None:
        """Chromium must not find a keyring control socket through the environment."""
        script = _text(KIOSK_SCRIPT)
        assert "unset GNOME_KEYRING_CONTROL GNOME_KEYRING_PID" in script
        assert 'export GNOME_KEYRING_CONTROL=""' in script

    def test_removes_locked_keyring_files(self) -> None:
        """Leftover login.keyring/user.keyring/default files are deleted."""
        script = _text(KIOSK_SCRIPT)
        assert 'rm -f "$HOME/.local/share/keyrings/"*.keyring' in script
        assert '"$HOME/.local/share/keyrings/default"' in script

    def test_chromium_gets_keyring_free_flags(self) -> None:
        """All three password-store flags are passed, before the URL argument."""
        script = _text(KIOSK_SCRIPT)
        url_index = script.index('"${URL}/?lite"')
        for flag in ("--password-store=basic", "--use-mock-keychain", "--disable-encryption"):
            assert script.index(flag) < url_index, f"{flag} must reach Chromium"

    def test_writes_keyring_autostart_overrides(self) -> None:
        """The kiosk user's autostart overrides self-heal an in-place update."""
        script = _text(KIOSK_SCRIPT)
        for desktop in KEYRING_DESKTOPS:
            assert desktop in script
        assert "Hidden=true" in script
        assert "X-GNOME-Autostart-enabled=false" in script


class TestInstallerDisablesKeyring:
    """install.sh (fresh install) and update.sh (in-place) both hide the keyring."""

    @pytest.mark.parametrize(
        "script", [INSTALL_SCRIPT, UPDATE_SCRIPT], ids=["install.sh", "update.sh"]
    )
    def test_writes_hidden_autostart_overrides(self, script: Path) -> None:
        """Each of the three gnome-keyring components is written Hidden=true."""
        text = _text(script)
        for desktop in KEYRING_DESKTOPS:
            assert desktop in text
        assert "Hidden=true" in text
        assert "X-GNOME-Autostart-enabled=false" in text

    @pytest.mark.parametrize(
        "script", [INSTALL_SCRIPT, UPDATE_SCRIPT], ids=["install.sh", "update.sh"]
    )
    def test_removes_stale_keyring_files(self, script: Path) -> None:
        """A Pi that booted to the desktop first has its locked keyring removed."""
        text = _text(script)
        assert "/.local/share/keyrings/" in text
        assert "*.keyring" in text


class TestShellExecution:
    """Syntax-check the deploy scripts and run start-kiosk.sh end to end."""

    @pytest.mark.parametrize(
        "script",
        [KIOSK_SCRIPT, INSTALL_SCRIPT, UPDATE_SCRIPT, SUDOERS_SCRIPT],
        ids=["start-kiosk.sh", "install.sh", "update.sh", "apply-sudoers.sh"],
    )
    def test_bash_syntax_ok(self, script: Path) -> None:
        """``bash -n`` parses each deploy script without a syntax error."""
        bash = _find_bash()
        result = subprocess.run(
            [bash, "-n", _shell_path(script, bash)],
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")

    def test_start_kiosk_suppresses_keyring_at_launch(self, tmp_path: Path) -> None:
        """Run the launcher with stub binaries and assert the keyring is gone.

        The stub Chromium records its argv plus the keyring environment it
        inherited. The launcher must delete every pre-seeded keyring file, write
        the three Hidden=true autostart overrides, and hand Chromium both the
        password-store flags and a blanked GNOME_KEYRING_CONTROL (with
        GNOME_KEYRING_PID unset).
        """
        bash = _find_bash()
        home = tmp_path / "home"
        stubs = tmp_path / "stubs"
        keyrings = home / ".local" / "share" / "keyrings"
        keyrings.mkdir(parents=True)
        stubs.mkdir()
        for name in ("login.keyring", "user.keyring", "default"):
            (keyrings / name).write_text("locked", encoding="utf-8")

        log_path = tmp_path / "chromium.log"
        _write_stub(
            stubs,
            "chromium",
            "{\n"
            "  printf 'ARGV_BEGIN\\n'\n"
            "  for arg in \"$@\"; do printf '%s\\n' \"$arg\"; done\n"
            "  printf 'CONTROL=[%s]\\n' \"${GNOME_KEYRING_CONTROL-<UNSET>}\"\n"
            "  printf 'PID=[%s]\\n' \"${GNOME_KEYRING_PID-<UNSET>}\"\n"
            '} > "$KIOSK_STUB_LOG"\n'
            "exit 0\n",
        )
        for name in ("curl", "xset", "unclutter"):
            _write_stub(stubs, name, "exit 0\n")

        # BASH_ENV re-asserts PATH: Git's bash prepends its own directories
        # (/mingw64/bin), which would otherwise win over the `curl` stub and make
        # the launcher sit in its 60 x 1 s backend wait.
        stub_path = _shell_path(stubs, bash)
        bash_env = tmp_path / "bash_env.sh"
        bash_env.write_text(
            f"PATH='{stub_path}:/usr/bin:/bin'\nexport PATH\n",
            encoding="utf-8",
            newline="\n",
        )

        env = dict(os.environ)
        env.update(
            {
                "HOME": _shell_path(home, bash),
                "PATH": f"{stub_path}:/usr/bin:/bin",
                "BASH_ENV": _shell_path(bash_env, bash),
                "KIOSK_STUB_LOG": _shell_path(log_path, bash),
                "GNOME_KEYRING_CONTROL": "/run/user/1000/keyring/control",
                "GNOME_KEYRING_PID": "999",
            }
        )
        result = subprocess.run(
            [bash, _shell_path(KIOSK_SCRIPT, bash)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            timeout=180,
            check=False,
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")

        # Pre-seeded locked keyrings are gone.
        assert not (keyrings / "login.keyring").exists()
        assert not (keyrings / "user.keyring").exists()
        assert not (keyrings / "default").exists()

        # The three gnome-keyring autostart components are hidden for next login.
        autostart = home / ".config" / "autostart"
        for desktop in KEYRING_DESKTOPS:
            override = autostart / desktop
            assert override.is_file(), f"{desktop} was not written"
            body = override.read_text(encoding="utf-8")
            assert "Hidden=true" in body
            assert "X-GNOME-Autostart-enabled=false" in body

        # Chromium got the keyring-free flags, the lite URL, and a clean env.
        log = log_path.read_text(encoding="utf-8")
        argv = log.split("ARGV_BEGIN", 1)[1]
        for expected in (
            "--kiosk",
            "--password-store=basic",
            "--use-mock-keychain",
            "--disable-encryption",
            "http://localhost:8000/?lite",
        ):
            assert expected in argv, f"{expected} missing from the Chromium argv"
        assert "CONTROL=[]" in log
        assert "PID=[<UNSET>]" in log
