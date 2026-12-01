"""Native executable entry point, including private worker dispatch."""
import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 3 and argv[0] == '--_oasis-cli-worker':
        from tfmutate.local_cli_gateway import run_worker

        return run_worker(argv[1:])
    # A compiled executable cannot interpret Python's ``-m`` worker command.
    # Keep this private, exact-arity route separate from the public CLI parser.
    if len(argv) == 2 and argv[0] == '--_oasis-gui-worker':
        import logging
        from pathlib import Path

        from tfmutate.gui.worker import run

        logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
        run(Path(argv[1]))
        return 0

    from tfmutate.cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    sys.exit(main())
