"""Shared command-line selection of a transport.

`--backend` names what the benchmark CLIs launch: `codex` or `claude`.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vista.backends.preflight import check_transport

BACKENDS = ("codex", "claude")
TRANSPORTS = {"codex": "codex", "claude": "claude"}


def transport_for(backend: str) -> str:
    try:
        return TRANSPORTS[backend]
    except KeyError:
        raise ValueError(f"Unknown backend {backend!r}") from None


def add_backend_arguments(
    parser: argparse.ArgumentParser, *, backends: tuple[str, ...] = BACKENDS
) -> None:
    # Imported here so naming an argument does not pull in a transport.
    from vista.backends.codex.runner import default_codex_auth_file

    parser.add_argument("--backend", choices=backends)
    parser.add_argument(
        "--auth-file",
        type=Path,
        # All benchmarks default to the file written by `codex login`.
        default=default_codex_auth_file(),
        help="Codex auth.json (default: ~/.codex/auth.json)",
    )
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--ca-bundle", type=Path)
    parser.add_argument("--task-timeout", type=int)
    if "claude" not in backends:
        return
    parser.add_argument("--claude-token-env", default="CLAUDE_CODE_OAUTH_TOKEN")
    parser.add_argument("--expected-model-id")
    parser.add_argument(
        "--compact-window",
        type=int,
        help="claude: auto-compaction window in tokens (default: provider or "
        "transport setting)",
    )
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        help="claude: CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    )


def validate_backend_arguments(
    args: argparse.Namespace, error: Callable[[str], Any]
) -> None:
    for name in ("compact_window", "max_output_tokens"):
        value = getattr(args, name, None)
        if value is not None and value < 1:
            error(f"--{name.replace('_', '-')} must be positive")


def prepare_backend(
    args: argparse.Namespace,
    error: Callable[[str], Any],
    *,
    check: Callable[[str, Path | None], tuple[Path, dict[str, Any]]] = check_transport,
) -> tuple[Callable[..., Any], dict[str, Any]]:
    """Validate credentials and the transport, then return (factory, provenance).

    Credential lookups happen before the transport check so a missing token is
    reported without touching Docker. Nothing here runs a model.
    """
    backend = args.backend
    transport = transport_for(backend)
    if backend == "codex":
        if args.auth_file is None or not args.auth_file.is_file():
            error("Codex run requires an existing --auth-file")
        from vista.backends.codex import create_backend

        binary, provenance = check(transport, args.binary)

        def factory(runtime, directory):
            return create_backend(
                runtime,
                directory=directory,
                auth_file=args.auth_file,
                binary=binary,
                ca_bundle=args.ca_bundle,
                task_timeout=args.task_timeout,
                image=provenance["container_image_id"],
            )

        return factory, provenance
    base_url = (
        os.environ.get("ARC3_CLAUDE_BASE_URL")
        or os.environ.get("ANTHROPIC_BASE_URL")
        or ""
    ).strip()
    token = (
        os.environ.get(args.claude_token_env)
        or (
            os.environ.get("ANTHROPIC_AUTH_TOKEN")
            or os.environ.get("ARC3_CODEX_BEARER_TOKEN")
            if base_url
            else None
        )
    )
    if not token:
        error(
            f"Claude run requires the {args.claude_token_env} environment variable"
        )
    from vista.backends.claude import create_backend
    from vista.backends.claude.provider import ANTHROPIC_PROVIDER, ClaudeCodeProvider

    binary, provenance = check(transport, args.binary)
    if base_url:
        provider = ClaudeCodeProvider(
            name="custom",
            credential_env="ANTHROPIC_AUTH_TOKEN",
            endpoint_protocol="anthropic-compatible",
            default_model=getattr(args, "model", None) or "agent2api/deepseek-v4.1-flash",
            default_context_window=258_400,
            default_base_url=base_url,
        )
    else:
        provider = ANTHROPIC_PROVIDER

    def factory(runtime, directory):
        return create_backend(
            runtime,
            directory=directory,
            oauth_token=token if provider.native else None,
            binary=binary,
            ca_bundle=args.ca_bundle,
            expected_model_id=args.expected_model_id,
            task_timeout=args.task_timeout,
            image=provenance["container_image_id"],
            provider=provider,
            provider_credential=None if provider.native else token,
            provider_base_url=None if provider.native else base_url,
            auto_compact_window=args.compact_window,
            max_output_tokens=args.max_output_tokens,
        )

    return factory, provenance
