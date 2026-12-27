"""Exercise the manager with a stand-in target adapter and terminal."""

import sys
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from solet_manager.cli_commands import _preview_with_interactive_decisions, run_create_command  # noqa: E402
from solet_manager.config import CreateConfig  # noqa: E402
from solet_manager.create import CreateManager  # noqa: E402
from solet_manager.models import CommandResult, ExitCode  # noqa: E402
from solet_manager.preview_engine import _setup_preview_result  # noqa: E402

from bootstrap_adapter.postgres_choice_text import POSTGRES_APP_WAITS, app_agent_text  # noqa: E402


def check_preview_names_the_state() -> None:
    """What `--json` prints: the error kind, and the adapter's sentence for the state."""
    window = app_agent_text(Path("/example"), "orchid").removeprefix(f"{POSTGRES_APP_WAITS} ")
    assert window.startswith("Nobody clicked OK in time. Run the same setup command again and ask the person to click OK in the window that comes, and in each further one."), window
    for first, rest in (
        (POSTGRES_APP_WAITS, window),
        ("PostgreSQL is installed on this Mac but not running.", "The person decides."),
    ):
        blocked = Mock(error_kind="postgres_choice_required", repair=f"{first} {rest}")
        evaluated = Mock(operation_results={"postgres_ready": blocked}, frontier=("x",), decision_errors={})
        plan = Mock(unresolved_decisions=(), operations=())
        with patch("solet_manager.preview_engine._decision_is_required", return_value=False), patch("solet_manager.preview_engine._required_decision_keys", return_value=()):
            result = _setup_preview_result(config=CreateConfig("orchid", Path("/example"), False), evaluated=evaluated, plan=plan, blocking=True, data={})
        printed = result.to_dict()
        assert printed["error_kind"] == "postgres_choice_required", printed
        assert (result.message, result.repair) == (first, rest), printed


def main() -> None:
    check_preview_names_the_state()
    with TemporaryDirectory() as folder:
        target = Path(folder)
        module = target / "bootstrap_adapter" / "postgres_choice.py"
        module.parent.mkdir()
        module.touch()
        config = CreateConfig("orchid", target, False)
        blocked = CommandResult("create_preview", "awaiting_user", "login", ExitCode.HUMAN_ACTION, error_kind="postgres_choice_required")
        ready = CommandResult("create_preview", "preview_ready", "ok", ExitCode.OK)
        manager = Mock()
        args = Namespace(yes=False, json=False, dry_run=False)
        with (
            patch("sys.stdin.isatty", return_value=True) as tty,
            patch("sys.stdout.isatty", return_value=True),
            patch("solet_manager.adapters.resolve_long_lived_python", return_value=Path("/example/python3.13")),
            patch("subprocess.run") as run,
            patch("solet_manager.cli_commands.prompt_discovered_decisions", return_value={}),
        ):
            manager.preview.side_effect = [blocked, ready]
            run.return_value.returncode = 0
            assert _preview_with_interactive_decisions(manager, config, args, {}, {})[0] == ready
            run.assert_called_once_with(["/example/python3.13", "-m", "bootstrap_adapter.postgres_choice", "orchid"], cwd=target)
            manager.preview.side_effect = None
            manager.preview.return_value = blocked
            run.reset_mock()
            for flag in ("yes", "json", "dry_run"):
                setattr(args, flag, True)
                assert _preview_with_interactive_decisions(manager, config, args, {}, {})[0] == blocked
                setattr(args, flag, False)
            ready.data["approval_fingerprint"] = "fresh"
            args.name = "orchid"
            args.decision = []
            args.config = args.target = args.autostart = args.contract_dir = args.resume_stage = None
            args.finish_recorded_create = False
            with (
                patch("solet_manager.cli_commands.load_create_config", return_value=config),
                patch("solet_manager.cli_commands._resolve_seed_lock"),
                patch("solet_manager.cli_commands.sealed_seed_bundle"),
                patch("solet_manager.cli_commands._approval_stop", return_value=None),
            ):
                manager.preview.side_effect = [ready, ready]
                manager.create.side_effect = [blocked, ready]
                assert run_create_command(args, Mock(), cast(type[CreateManager], Mock(return_value=manager))) == ready
                assert manager.create.call_count == 2
                run.assert_called_once()
                assert "héllo-99" not in repr((manager.mock_calls, ready.data, blocked.data, run.mock_calls))
                manager.preview.side_effect = [ready]
                manager.create.side_effect = [ready]
                assert run_create_command(args, Mock(), cast(type[CreateManager], Mock(return_value=manager))) == ready
                run.assert_called_once()
                run.reset_mock()
                manager.preview.side_effect = None
            tty.return_value = False
            assert _preview_with_interactive_decisions(manager, config, args, {}, {})[0] == blocked
            run.assert_not_called()


if __name__ == "__main__":
    main()
