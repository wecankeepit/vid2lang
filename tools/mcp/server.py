#!/usr/bin/env python3
"""An MCP server over the vid2lang API.

the owner's day-to-day is Claude Code, so the useful shape for this project is not a web page
or a CLI but a set of tools an assistant can call directly. Every tool here is one API
request — the same endpoints the CLI and any script use — so there is one surface with three
front doors rather than three implementations.

Speaks MCP over stdio with no dependencies beyond the standard library and the worker
package, because a server that needs installing is a server that does not get registered.

Register it with Claude Code:

    claude mcp add vid2lang -- /path/to/worker/.venv/bin/python /path/to/tools/mcp/server.py

It reads VID2LANG_API_KEY from ~/.config/vid2lang/secrets.env, like everything else here.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "worker" / "src"))

from vid2lang_worker.api_client import ApiClient, ApiClientError  # noqa: E402
from vid2lang_worker.config import load  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "vid2lang_process",
        "description": (
            "Analyse a YouTube or Facebook URL end to end and return the finished report as "
            "Markdown. Creates a job, waits for it, then fetches the report. This can take "
            "many minutes for a long video: the transcript is produced by Whisper on a local "
            "machine at roughly real time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "A video, playlist or channel URL."},
                "timeoutSeconds": {"type": "number", "default": 3600},
            },
            "required": ["url"],
        },
    },
    {
        "name": "vid2lang_create_job",
        "description": (
            "Queue one or more URLs for analysis and return immediately with the job id. Use "
            "this rather than vid2lang_process when the caller should not be blocked, then "
            "poll with vid2lang_job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "engines": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["urls"],
        },
    },
    {
        "name": "vid2lang_job",
        "description": "The status and per-video counts of one job.",
        "inputSchema": {
            "type": "object",
            "properties": {"jobId": {"type": "string"}},
            "required": ["jobId"],
        },
    },
    {
        "name": "vid2lang_report",
        "description": (
            "One video's finished report. `format: md` returns the rendered Markdown, which "
            "is the artefact of record; `format: json` returns its front matter and sections "
            "parsed out of that same file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "videoId": {"type": "string"},
                "engine": {"type": "string", "default": "gemini"},
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
            },
            "required": ["videoId"],
        },
    },
    {
        "name": "vid2lang_search_reports",
        "description": (
            "Search the reports already in this archive, by free text over title, channel and "
            "summary. This searches what has been analysed, not YouTube."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "channel": {"type": "string"},
                "page": {"type": "integer", "default": 1},
            },
        },
    },
    {
        "name": "vid2lang_search_captions",
        "description": (
            "Search captions across YouTube via Filmot, to find videos worth analysing. This "
            "searches YouTube, not the archive, and draws on a quota of a thousand requests a "
            "month for the whole project — so use it to find things, not to browse."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "channelId": {"type": "string"},
            },
            "required": ["query"],
        },
    },
]


def call_tool(client: ApiClient, name: str, arguments: dict[str, Any]) -> Any:
    if name == "vid2lang_process":
        created = client.create_job([arguments["url"]])
        client.wait_for_job(
            created["jobId"], timeout_seconds=float(arguments.get("timeoutSeconds") or 3600)
        )
        reports = [
            client.report(video_id, fmt="md").get("markdown", "")
            for video_id in created.get("videoIds") or []
        ]
        return "\n\n---\n\n".join(reports) or "The job finished but produced no report."
    if name == "vid2lang_create_job":
        return client.create_job(arguments["urls"], engines=arguments.get("engines"))
    if name == "vid2lang_job":
        return client.job(arguments["jobId"])
    if name == "vid2lang_report":
        report = client.report(
            arguments["videoId"],
            engine=arguments.get("engine", "gemini"),
            fmt=arguments.get("format", "md"),
        )
        return report.get("markdown") if arguments.get("format", "md") == "md" else report
    if name == "vid2lang_search_reports":
        return client.reports(
            query=arguments.get("query"),
            channel=arguments.get("channel"),
            page=int(arguments.get("page") or 1),
        )
    if name == "vid2lang_search_captions":
        return client.search(arguments["query"], channel_id=arguments.get("channelId"))
    raise ApiClientError(f"no such tool: {name}")


def respond(message_id: Any, result: Any = None, error: dict | None = None) -> None:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main() -> int:
    config = load()
    client: ApiClient | None = None
    try:
        client = ApiClient(config.api_key or "", base_url=config.api_base_url)
    except ApiClientError as error:
        # Started without a key: the server still speaks the protocol so the host can report
        # a useful failure rather than a dead pipe, and every tool call says what is missing.
        print(f"vid2lang mcp: {error}", file=sys.stderr)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = message.get("method")
        message_id = message.get("id")

        if method == "initialize":
            respond(
                message_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "vid2lang", "version": "1.0.0"},
                },
            )
        elif method == "tools/list":
            respond(message_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name", "")
            arguments = params.get("arguments") or {}
            if client is None:
                respond(
                    message_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "No API key configured. Set VID2LANG_API_KEY in "
                                    "~/.config/vid2lang/secrets.env; create a key on the "
                                    "Settings page."
                                ),
                            }
                        ],
                        "isError": True,
                    },
                )
                continue
            try:
                result = call_tool(client, name, arguments)
                text = result if isinstance(result, str) else json.dumps(result, indent=2)
                respond(message_id, {"content": [{"type": "text", "text": text}]})
            except ApiClientError as error:
                # Reported as tool content rather than a protocol error: the assistant should
                # see "that video has no report yet" and be able to act on it, not receive a
                # transport failure it can only give up on.
                respond(
                    message_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": f"{f'[{error.code}] ' if error.code else ''}{error}",
                            }
                        ],
                        "isError": True,
                    },
                )
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif message_id is not None:
            respond(message_id, error={"code": -32601, "message": f"unknown method {method}"})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
