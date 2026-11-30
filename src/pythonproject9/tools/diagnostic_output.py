import asyncio
import re

from pythonproject9.tools.executor import ToolExecutionError


_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^\r\n-]*PRIVATE KEY-----.*?(?:-----END [^\r\n-]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_HEADER = re.compile(
    r"""(?im)(\b(?:authorization|proxy-authorization|set-cookie|cookie)\b["']?\s*[:=]\s*)[^\r\n]+"""
)
_SECRET = re.compile(
    r"""(?i)(\b[\w-]*(?:password|passwd|pwd|passphrase|secret|token|api[-_]?key|access[-_]?key)["']?\s*[:=]\s*)(?:"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'|[^\s,;&}]+)"""
)
_URL_CREDENTIALS = re.compile(r"(://)[^/\s@]+@")
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}) ")


async def read_command(
    *args: str, byte_limit: int, include_stderr: bool = False,
) -> tuple[int, str, bool]:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if include_stderr else asyncio.subprocess.DEVNULL,
            limit=8192,
        )
    except (OSError, NotImplementedError):
        raise ToolExecutionError("本机无法运行配置的诊断命令。") from None

    data = bytearray()
    assert process.stdout is not None
    try:
        while len(data) <= byte_limit:
            chunk = await process.stdout.read(min(8192, byte_limit + 1 - len(data)))
            if not chunk:
                return await process.wait(), data.decode("utf-8", errors="replace"), False
            data.extend(chunk)
        # An incomplete line may contain a partially read credential.
        complete, _, _ = data[:byte_limit].rpartition(b"\n")
        return 0, complete.removesuffix(b"\r").decode("utf-8", errors="replace"), True
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def log_excerpt(text: str, max_chars: int, truncated: bool, *, timestamped: bool = False) -> dict:
    text = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", text)
    text = _HEADER.sub(r"\1[REDACTED]", text)
    text = _SECRET.sub(r"\1[REDACTED]", text)
    text = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", text)
    text = _BEARER.sub("Bearer [REDACTED]", text)
    text = _JWT.sub("[REDACTED JWT]", text)
    text = _CONTROL.sub("", text)

    # Deduplicate after redaction. Keep the first timestamp of repeated Docker messages.
    lines = {}
    for line in (line.strip() for line in text.splitlines() if line.strip()):
        key = _TIMESTAMP.sub("", line) if timestamped else line
        lines.setdefault(key, line)
    excerpt = "\n".join(lines.values())
    return {"excerpt": excerpt[:max_chars], "truncated": truncated or len(excerpt) > max_chars}
