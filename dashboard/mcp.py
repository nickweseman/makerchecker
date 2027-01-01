"""Pure-stdlib MCP (Model Context Protocol) Streamable HTTP handler for Maker-Checker."""

from __future__ import annotations

import json
import urllib.parse
from typing import TYPE_CHECKING, Any

from runner.config import VALID_AGENTS, VALID_MODES

from .oauth import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE

if TYPE_CHECKING:
    from .server import DashboardApp

READ_TOOLS = frozenset({"get_status", "get_queue", "get_logs", "search_items", "list_github_repos"})
WRITE_TOOLS = frozenset(
    {
        "refresh_quotas",
        "update_assignment",
        "add_watched_repo",
        "remove_watched_repo",
        "reassign_parked_item",
        "confirm_preexisting_item",
        "authorize_extra_rounds",
        "resolve_needs_nick",
        "create_task_issue",
    }
)

SERVER_NAME = "makerchecker"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

SERVER_INSTRUCTIONS = (
    "Maker-Checker Agent System control plane. Use these tools to inspect runner status, "
    "in-flight PRs, queue, parked items, quotas, and audit logs; configure maker/checker "
    "assignments and watched repositories; unpark or confirm items; and enqueue new "
    "Maker-Checker GitHub issues on watched repositories."
)

ALLOWED_ORIGIN_HOSTS = {
    "localhost",
    "127.0.0.1",
    "::1",
    "makerchecker.nickweseman.com",
}


def is_allowed_origin(origin: str | None) -> bool:
    """Validate Origin header on /mcp to prevent DNS rebinding from untrusted browser origins."""
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        host = (parsed.hostname or "").lower()
        return host in ALLOWED_ORIGIN_HOSTS
    except Exception:
        return False


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_definitions() -> list[dict[str, Any]]:
    agent_enum = list(VALID_AGENTS)
    mode_enum = list(VALID_MODES)
    return [
        {
            "name": "get_status",
            "description": (
                "Get full Maker-Checker status including runner health, active agy account, "
                "Antigravity GUI state, maker/checker config, next assignment, running slots, "
                "items waiting on CI, queue, parked items, quotas (with age and errors in quota_status, required burn rates in quota_urgency, and the most urgent account in use_next), watched repos, and recent audit logs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "log_lines": {
                        "type": "integer",
                        "description": "Number of recent audit log entries to include (0-200, default 25).",
                        "minimum": 0,
                        "maximum": 200,
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
        {
            "name": "get_queue",
            "description": (
                "Get running slots, items waiting on CI (with separate build-artifact and test status), "
                "needs_nick items (blocked on Nick with reason, question and options, rounds, age, verdict summary), "
                "attention items (open but not moving, without a label, or broken after the merge), "
                "queued items (with waiting_reason), parked items, and next assignment."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
        {
            "name": "get_logs",
            "description": "Read recent entries from the Maker-Checker runner audit log.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of log entries to return (1-200, default 50).",
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "event": {
                        "type": "string",
                        "description": "Optional case-insensitive substring filter on event name or message.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
        {
            "name": "search_items",
            "description": (
                "Search by words across issues and PRs (running, needs Nick, needs a look, waiting on CI, parked, queued "
                "and the last completed), watched repos, and the last 200 audit log entries. Returns status, date and GitHub link."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Words from a title, repo, number, agent, status, reason or log message. Any word may match; best matches first.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results (1-50, default 20).",
                        "minimum": 1,
                        "maximum": 50,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
        {
            "name": "refresh_quotas",
            "description": (
                "Refresh live quotas for Claude and the currently active agy account ONLY "
                "(never switches accounts)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": True},
        },
        {
            "name": "update_assignment",
            "description": (
                "Update the Maker-Checker assignment (maker, checker, and/or mode) for the next PR. "
                "Maker and checker cannot be identical."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "maker": {
                        "type": "string",
                        "enum": agent_enum,
                        "description": "Agent to assign as Maker.",
                    },
                    "checker": {
                        "type": "string",
                        "enum": agent_enum,
                        "description": "Agent to assign as Checker.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": mode_enum,
                        "description": "Assignment mode: 'persistent' or 'round_robin'.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False},
        },
        {
            "name": "list_github_repos",
            "description": (
                "List accessible GitHub repositories (owner + collaborator, private included, "
                "excluding the system repo) and whether each is currently watched."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "description": "Force a fresh GitHub API fetch instead of using the cached list.",
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": True},
        },
        {
            "name": "add_watched_repo",
            "description": (
                "Add a GitHub repository ('owner/name') to the Maker-Checker watch list, "
                "auto-create state labels, and prepare the local clone in the background."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository slug in 'owner/name' format.",
                    },
                    "test_command": {
                        "type": "string",
                        "description": "Optional test command override (e.g. 'npm test').",
                    },
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "openWorldHint": True},
        },
        {
            "name": "remove_watched_repo",
            "description": "Remove a GitHub repository ('owner/name') from the Maker-Checker watch list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository slug in 'owner/name' format.",
                    }
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "reassign_parked_item",
            "description": (
                "Reassign a quota-parked item (e.g. 'owner/repo#12') to the current configured "
                "maker/checker pair so the runner re-preflights it on the next poll."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "Parked item key in 'owner/repo#number' format.",
                    }
                },
                "required": ["key"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False},
        },
        {
            "name": "confirm_preexisting_item",
            "description": (
                "Confirm a pre-existing labeled issue or PR on a watched repo so the runner "
                "picks it up on the next poll."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Watched repository slug in 'owner/name' format.",
                    },
                    "number": {
                        "type": "integer",
                        "description": "Issue or PR number to confirm.",
                        "minimum": 1,
                    },
                },
                "required": ["repo", "number"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False},
        },
        {
            "name": "authorize_extra_rounds",
            "description": (
                "Authorize extra Maker-Checker rounds for an item blocked only on CI capacity/evidence "
                "(no blocking code defects), flipping `ci-blocked` back to `needs-checker` or `needs-maker`."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Watched repository slug in 'owner/name' format.",
                    },
                    "number": {
                        "type": "integer",
                        "description": "PR or issue number to authorize extra rounds for.",
                        "minimum": 1,
                    },
                    "extra_rounds": {
                        "type": "integer",
                        "description": "Number of extra rounds to grant (1-5, default 2).",
                        "minimum": 1,
                        "maximum": 5,
                    },
                    "target_label": {
                        "type": "string",
                        "enum": ["needs-checker", "needs-maker"],
                        "description": "Label to apply after removing ci-blocked (default 'needs-checker').",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["pr", "issue"],
                        "description": "Whether number refers to a 'pr' (default) or 'issue'.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional note recorded in the PR/issue comment.",
                    },
                },
                "required": ["repo", "number"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": True},
        },
        {
            "name": "resolve_needs_nick",
            "description": (
                "Act on a needs-nick or attention item directly: flip to 'needs-maker' (optionally authorizing extra rounds), "
                "flip to 'needs-checker', 'park' (set aside with the `parked` label, still open), or 'close'. A reason given with a flip is also "
                "posted on the linked issue, where the agents read it."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Watched repository slug in 'owner/name' format.",
                    },
                    "number": {
                        "type": "integer",
                        "description": "PR or issue number.",
                        "minimum": 1,
                    },
                    "action": {
                        "type": "string",
                        "enum": ["needs-maker", "needs-checker", "park", "close"],
                        "description": "Action to perform on the needs-nick item.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["pr", "issue"],
                        "description": "Whether number refers to a 'pr' (default) or 'issue'.",
                    },
                    "extra_rounds": {
                        "type": "integer",
                        "description": "Extra rounds to authorize when flipping to needs-maker/needs-checker (0-5, default 2).",
                        "minimum": 0,
                        "maximum": 5,
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional note to post on the GitHub item.",
                    },
                },
                "required": ["repo", "number", "action"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": True},
        },
        {
            "name": "create_task_issue",
            "description": (
                "Create a structured Maker-Checker GitHub issue on a watched repository with "
                "the 'needs-maker' label (and optional 'fast-lane' label for mechanical/low-risk "
                "maker-only changes)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Watched repository slug in 'owner/name' format.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Issue title (will be prefixed with '[MC] ' if not already present).",
                    },
                    "goal": {
                        "type": "string",
                        "description": "Clear, concise Goal / Mini-Spec describing the change.",
                    },
                    "acceptance_criteria": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Binary, independently verifiable acceptance criteria (formatted as A1, A2, ...).",
                    },
                    "in_scope": {
                        "type": "string",
                        "description": "Optional summary of what is in scope.",
                    },
                    "out_of_scope": {
                        "type": "string",
                        "description": "Optional summary of what is out of scope.",
                    },
                    "size": {
                        "type": "string",
                        "enum": ["S", "M", "L"],
                        "description": "Optional task size ('S', 'M', or 'L'; default 'S').",
                    },
                    "fast_lane": {
                        "type": "boolean",
                        "description": "If true, also apply 'fast-lane' (skip Checker, auto-merge if tests pass).",
                    },
                    "test_commands": {
                        "type": "string",
                        "description": "Optional verification test command(s).",
                    },
                    "context": {
                        "type": "string",
                        "description": "Optional pointers to relevant files, docs, or constraints.",
                    },
                },
                "required": ["repo", "title", "goal", "acceptance_criteria"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "openWorldHint": True},
        },
    ]


def _resource_definitions() -> list[dict[str, Any]]:
    return [
        {
            "uri": "makerchecker://state",
            "name": "Maker-Checker State",
            "description": "Live dashboard and runner state snapshot (JSON).",
            "mimeType": "application/json",
        },
        {
            "uri": "makerchecker://config",
            "name": "Maker-Checker Config",
            "description": "Current runner configuration including maker/checker/mode and watched repos (JSON).",
            "mimeType": "application/json",
        },
        {
            "uri": "makerchecker://logs",
            "name": "Maker-Checker Audit Logs",
            "description": "Recent runner audit log tail entries (JSON).",
            "mimeType": "application/json",
        },
    ]


def _format_task_issue_body(args: dict[str, Any]) -> str:
    goal = str(args.get("goal") or "").strip()
    criteria = args.get("acceptance_criteria") or []
    in_scope = str(args.get("in_scope") or "").strip() or "See Goal / Mini-Spec above."
    out_of_scope = str(args.get("out_of_scope") or "").strip() or "Unrelated refactoring or changes outside stated criteria."
    size = str(args.get("size") or "S").strip().upper()
    if size not in ("S", "M", "L"):
        size = "S"
    fast_lane = bool(args.get("fast_lane", False))
    lane = "fast-lane" if fast_lane else "standard"
    test_commands = str(args.get("test_commands") or "").strip() or "Run repository test suite."
    context = str(args.get("context") or "").strip()

    criteria_lines = []
    for idx, item in enumerate(criteria, start=1):
        text = str(item).strip()
        if text:
            criteria_lines.append(f"- [ ] **A{idx}:** {text}")

    lines = [
        "## Goal / Mini-Spec",
        "",
        goal,
        "",
        "## Scope & Non-Goals",
        "",
        f"- **In scope:** {in_scope}",
        f"- **Out of scope:** {out_of_scope}",
        "",
        "## Size & Lane",
        "",
        f"- **Size:** `{size}`",
        f"- **Lane:** `{lane}`",
        "",
        "## Acceptance Criteria",
        "",
        *criteria_lines,
        "",
        "## Verification & Safety Checks",
        "",
        f"- **Test command(s):** {test_commands}",
    ]
    if context:
        lines.extend(["", "## Context & References", "", context])
    return "\n".join(lines).strip() + "\n"


class MCPDispatcher:
    """Stateless JSON-RPC 2.0 dispatcher implementing MCP Streamable HTTP."""

    def __init__(self, app: DashboardApp):
        self.app = app

    def handle_payload(
        self,
        payload: Any,
        scopes: frozenset[str] | None = None,
    ) -> tuple[int, Any | None]:
        """Process a parsed JSON-RPC 2.0 message or batch.

        Returns `(http_status, response_body_or_None)`.
        Notifications return `(202, None)` per the MCP Streamable HTTP specification.
        """
        effective_scopes = frozenset(ALL_SCOPES) if scopes is None else scopes
        if isinstance(payload, list):
            if not payload:
                return 400, _jsonrpc_error(None, -32600, "Invalid Request: empty batch")
            responses: list[dict[str, Any]] = []
            for item in payload:
                resp = self._handle_single(item, effective_scopes)
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return 202, None
            return 200, responses

        if not isinstance(payload, dict):
            return 400, _jsonrpc_error(None, -32600, "Invalid Request: body must be a JSON object or array")

        resp = self._handle_single(payload, effective_scopes)
        if resp is None:
            return 202, None
        return 200, resp

    def _handle_single(self, msg: Any, scopes: frozenset[str]) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing jsonrpc '2.0'")

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")

        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

        # JSON-RPC notifications (no "id") produce no response body
        if not has_id:
            return None

        try:
            if method == "initialize":
                return _jsonrpc_result(req_id, self._handle_initialize(params))
            if method == "ping":
                return _jsonrpc_result(req_id, {})
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": _tool_definitions()})
            if method == "tools/call":
                return _jsonrpc_result(req_id, self._handle_tool_call(params, scopes))
            if method == "resources/list":
                return _jsonrpc_result(req_id, {"resources": _resource_definitions()})
            if method == "resources/read":
                if SCOPE_READ not in scopes:
                    return _jsonrpc_error(req_id, -32001, f"Insufficient scope: requires '{SCOPE_READ}'")
                return _jsonrpc_result(req_id, self._handle_resource_read(params))
            return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except KeyError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "").strip()
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
            "instructions": SERVER_INSTRUCTIONS,
        }

    def _handle_resource_read(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = str(params.get("uri") or "").strip()
        if not uri:
            raise ValueError("Missing 'uri' parameter")
        payload = self.app.get_dashboard_payload()
        if uri == "makerchecker://state":
            data: Any = payload
        elif uri == "makerchecker://config":
            data = payload.get("config") or {}
        elif uri == "makerchecker://logs":
            data = payload.get("log_tail") or []
        else:
            raise ValueError(f"Unknown resource URI: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, indent=2),
                }
            ]
        }

    def _handle_tool_call(self, params: dict[str, Any], scopes: frozenset[str]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        if not name:
            raise ValueError("Missing tool 'name'")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError("Tool 'arguments' must be an object")

        if name in WRITE_TOOLS and SCOPE_WRITE not in scopes:
            return {
                "content": [{"type": "text", "text": f"Insufficient scope: tool '{name}' requires '{SCOPE_WRITE}'"}],
                "isError": True,
            }
        if name in READ_TOOLS and SCOPE_READ not in scopes:
            return {
                "content": [{"type": "text", "text": f"Insufficient scope: tool '{name}' requires '{SCOPE_READ}'"}],
                "isError": True,
            }

        try:
            result = self._execute_tool(name, args)
            return {
                "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                "isError": False,
            }
        except KeyError as exc:
            return {
                "content": [{"type": "text", "text": f"Not found: {exc.args[0] if exc.args else exc}"}],
                "isError": True,
            }
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }

    def _execute_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "get_status":
            payload = self.app.get_dashboard_payload()
            raw_lines = args.get("log_lines")
            log_lines = 25 if raw_lines is None else int(raw_lines)
            log_lines = max(0, min(200, log_lines))
            if log_lines == 0:
                payload["log_tail"] = []
            elif log_lines > 50:
                payload["log_tail"] = self.app.get_log_tail(log_lines)
            else:
                tail = payload.get("log_tail") or []
                payload["log_tail"] = tail[-log_lines:]
            return payload

        if name == "get_queue":
            payload = self.app.get_dashboard_payload()
            return {
                "now": payload.get("now"),
                "runner": payload.get("runner"),
                "next_assignment": payload.get("next_assignment"),
                "in_flight": payload.get("in_flight"),
                "slots": payload.get("slots") or {},
                "ci_pending": payload.get("ci_pending") or {},
                "needs_nick": payload.get("needs_nick") or [],
                "attention": payload.get("attention") or [],
                "queue": payload.get("queue") or [],
                "parked": payload.get("parked") or {},
            }

        if name == "get_logs":
            raw_limit = args.get("limit")
            limit = max(1, min(200, 50 if raw_limit is None else int(raw_limit)))
            event_filter = str(args.get("event") or "").strip().lower()
            entries = self.app.get_log_tail(200 if event_filter else limit)
            if event_filter:
                entries = [
                    e
                    for e in entries
                    if event_filter in str(e.get("event", "")).lower()
                    or event_filter in str(e.get("message", "")).lower()
                ]
            return {"count": len(entries[-limit:]), "entries": entries[-limit:]}

        if name == "search_items":
            raw_limit = args.get("limit")
            return self.app.search_items(str(args.get("query") or ""), 20 if raw_limit is None else int(raw_limit))

        if name == "refresh_quotas":
            payload = self.app.refresh_active_quotas()
            return {
                "now": payload.get("now"),
                "active_agy_account": payload.get("active_agy_account"),
                "quotas": payload.get("quotas"),
            }

        if name == "update_assignment":
            body: dict[str, Any] = {}
            for key in ("maker", "checker", "mode"):
                if key in args and args[key] is not None:
                    body[key] = args[key]
            if not body:
                raise ValueError("Provide at least one of 'maker', 'checker', or 'mode'")
            payload = self.app.update_assignment(body)
            return {
                "config": payload.get("config"),
                "same_model_warning": payload.get("same_model_warning"),
                "next_assignment": payload.get("next_assignment"),
            }

        if name == "list_github_repos":
            refresh = bool(args.get("refresh", False))
            return self.app.list_repos(force_refresh=refresh)

        if name == "add_watched_repo":
            repo = str(args.get("repo") or "").strip()
            if not repo:
                raise ValueError("Missing 'repo'")
            body = {"repo": repo}
            if "test_command" in args and args["test_command"] is not None:
                body["test_command"] = str(args["test_command"])
            res = self.app.add_watched_repo(body)
            return {
                "repo": res["repo"],
                "created_labels": res["created_labels"],
                "label_error": res["label_error"],
                # Cloning continues in the background; get_status shows the final clone_status
                "clone_status": res["clone_status"],
                "clone_error": res["clone_error"],
            }

        if name == "remove_watched_repo":
            repo = str(args.get("repo") or "").strip()
            if not repo:
                raise ValueError("Missing 'repo'")
            payload = self.app.remove_watched_repo(repo)
            return {
                "removed": repo,
                "watched_repos": (payload.get("config") or {}).get("watched_repos", []),
            }

        if name == "reassign_parked_item":
            key = str(args.get("key") or "").strip()
            if not key:
                raise ValueError("Missing 'key'")
            payload = self.app.reassign_parked_item(key)
            return {
                "reassigned": key,
                "reassign_requests": (payload.get("config") or {}).get("reassign_requests", {}),
            }

        if name == "confirm_preexisting_item":
            repo = str(args.get("repo") or "").strip()
            number = int(args.get("number") or 0)
            if not repo or number <= 0:
                raise ValueError("Missing 'repo' or valid 'number'")
            payload = self.app.confirm_preexisting_item(repo, number)
            return {
                "confirmed": f"{repo}#{number}",
                "watched_repos": (payload.get("config") or {}).get("watched_repos", []),
            }

        if name == "authorize_extra_rounds":
            repo = str(args.get("repo") or "").strip()
            number = int(args.get("number") or 0)
            if not repo or number <= 0:
                raise ValueError("Missing 'repo' or valid 'number'")
            extra_rounds = int(args.get("extra_rounds") or 2)
            target_label = str(args.get("target_label") or "needs-checker").strip()
            kind = str(args.get("kind") or "pr").strip()
            reason = str(args.get("reason") or "")
            payload = self.app.authorize_extra_rounds(
                repo=repo,
                number=number,
                extra_rounds=extra_rounds,
                target_label=target_label,
                kind=kind,
                reason=reason,
            )
            return {
                "authorized": f"{repo}#{number}",
                "extra_rounds": extra_rounds,
                "target_label": target_label,
                "extra_round_grants": (payload.get("config") or {}).get("extra_round_grants", {}),
            }

        if name == "resolve_needs_nick":
            repo = str(args.get("repo") or "").strip()
            number = int(args.get("number") or 0)
            action = str(args.get("action") or "").strip()
            if not repo or number <= 0 or not action:
                raise ValueError("Missing 'repo', valid 'number', or 'action'")
            kind = str(args.get("kind") or "pr").strip()
            extra_rounds = int(args["extra_rounds"]) if args.get("extra_rounds") is not None else 2
            reason = str(args.get("reason") or "")
            payload = self.app.resolve_needs_nick_item(
                repo=repo,
                number=number,
                action=action,
                kind=kind,
                extra_rounds=extra_rounds,
                reason=reason,
            )
            return {
                "resolved": f"{repo}#{number}",
                "action": action,
                "needs_nick": payload.get("needs_nick") or [],
            }

        if name == "create_task_issue":
            repo = str(args.get("repo") or "").strip()
            title = str(args.get("title") or "").strip()
            goal = str(args.get("goal") or "").strip()
            criteria = args.get("acceptance_criteria")
            if not repo:
                raise ValueError("Missing 'repo'")
            if not title:
                raise ValueError("Missing 'title'")
            if not goal:
                raise ValueError("Missing 'goal'")
            if not isinstance(criteria, list) or not [c for c in criteria if str(c).strip()]:
                raise ValueError("Provide at least one non-empty item in 'acceptance_criteria'")
            if not title.startswith("[MC]"):
                title = f"[MC] {title}"
            labels = ["needs-maker"]
            if bool(args.get("fast_lane", False)):
                labels.append("fast-lane")
            body_md = _format_task_issue_body(args)
            return self.app.create_task_issue(repo=repo, title=title, body=body_md, labels=labels)

        raise ValueError(f"Unknown tool: {name}")
