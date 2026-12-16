"""Save the English captions of a YouTube playlist to Google Drive."""


def main(argv: list[str] | None = None) -> int:
    """The yt2drive command; yt2drive.cli.main under its older entry-point name."""
    from yt2drive.cli import main as cli_main

    return cli_main(argv)
