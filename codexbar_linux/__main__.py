"""Entrypoint for codexbar-linux."""

import argparse
import json
import sys

from . import __version__


def _json_output() -> None:
    from .codexbar import fetch_all
    from .config import load_config
    from .state import snapshot

    cfg = load_config()
    print(json.dumps(snapshot(fetch_all(enabled=cfg.enabled_providers, accounts=cfg.accounts), None), sort_keys=True))


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quotalantern",
        description="AI usage, quotas, resets and costs in your Linux tray. Run without options to start the tray.",
    )
    parser.add_argument("--version", action="version", version=f"QuotaLantern {__version__}")
    parser.add_argument("--json", action="store_true", help="Print one usage snapshot as JSON and exit")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check local desktop integration without reading credentials or using the network",
    )
    parser.add_argument(
        "--orla-export",
        choices=("enable", "disable", "status"),
        help="Manage the opt-in Orla quota export; never fetches providers",
    )
    parser.add_argument("--uninstall", action="store_true",
                        help="Remove the installed app; settings, history and sign-ins stay")
    parser.add_argument("--purge", action="store_true",
                        help="With --uninstall: also delete settings, history, saved keys and extra accounts")
    parser.add_argument("--dry-run", action="store_true", help="With --uninstall: only list what would be removed")
    parser.add_argument("--yes", action="store_true", help="With --uninstall --purge: do not ask for confirmation")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument("--foreground", action="store_true", help="Keep the installed tray attached to the terminal for debugging")
    return parser


def parse_arguments() -> argparse.Namespace:
    parser = argument_parser()
    args = parser.parse_args()
    if (args.purge or args.dry_run or args.yes) and not args.uninstall:
        parser.error("--purge, --dry-run and --yes only work with --uninstall")
    return args


def main() -> None:
    args = parse_arguments()

    if args.uninstall:
        from .uninstall import uninstall

        raise SystemExit(uninstall(purge=args.purge, dry_run=args.dry_run, assume_yes=args.yes))

    if args.check:
        from .diagnostics import platform_report

        print(json.dumps(platform_report(), indent=2, sort_keys=True))
        return

    if args.orla_export:
        from .orla_export import ExportError, command

        try:
            print(json.dumps(command(args.orla_export), sort_keys=True))
        except ExportError as exc:
            print(json.dumps({"error": exc.code}), file=sys.stderr)
            raise SystemExit(1) from None
        return

    if args.json:
        _json_output()
        return

    from .app import CodexBarLinuxApp

    app = CodexBarLinuxApp(verbose=args.verbose)
    try:
        app.run()
    except KeyboardInterrupt:
        app.quit()


if __name__ == "__main__":
    main()
