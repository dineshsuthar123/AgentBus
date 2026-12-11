"""Decode captured process bytes without using the parent's locale."""

from subprocess import CompletedProcess


class SubprocessOutputError(ValueError):
    """A captured stream was unavailable or an output protocol was invalid."""


def captured_streams(result: CompletedProcess[bytes]) -> tuple[bytes, bytes]:
    if not isinstance(result.stdout, bytes):
        raise SubprocessOutputError("Subprocess stdout was not captured.")
    if not isinstance(result.stderr, bytes):
        raise SubprocessOutputError("Subprocess stderr was not captured.")
    return result.stdout, result.stderr


def decode_diagnostic(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def decode_git_output(data: bytes, *, nul_delimited: bool = False) -> str:
    try:
        output = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SubprocessOutputError("Git stdout is not valid UTF-8.") from None
    if nul_delimited:
        if output and not output.endswith("\0"):
            raise SubprocessOutputError("Git stdout omitted its final NUL delimiter.")
        return output
    return output.replace("\r\n", "\n").replace("\r", "\n")
