#!/usr/bin/env python3
"""Context window usage report for Antigravity 2.0 conversations.

A port of the agy CLI `/context` command (cli/model.ContextModel in agy 1.4.4).
The CLI reads the live trajectory from memory; this script reads the same
protobufs from the conversation database (`steps` and `gen_metadata` tables).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from urllib.parse import unquote, urlparse

# --- protobuf ----------------------------------------------------------------


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint")


class Msg:
    """Lazily decoded protobuf message: field number -> list of raw values."""

    def __init__(self, buf: bytes | None):
        self.fields: dict[int, list] = {}
        pos, n = 0, len(buf or b"")
        while pos < n:
            try:
                tag, pos = read_varint(buf, pos)
                fn, wt = tag >> 3, tag & 7
                if wt == 0:
                    val, pos = read_varint(buf, pos)
                elif wt == 2:
                    ln, pos = read_varint(buf, pos)
                    val = buf[pos : pos + ln]
                    pos += ln
                elif wt == 1:
                    val, pos = buf[pos : pos + 8], pos + 8
                elif wt == 5:
                    val, pos = buf[pos : pos + 4], pos + 4
                else:
                    break
            except ValueError:
                break
            self.fields.setdefault(fn, []).append(val)

    def has(self, fn: int) -> bool:
        return fn in self.fields

    def int(self, fn: int, signed32: bool = False) -> int:
        v = self.fields.get(fn, [0])[-1]
        v = v if isinstance(v, int) else 0
        if signed32 and v >= 1 << 63:
            v -= 1 << 64
        return v

    def bytes(self, fn: int) -> bytes:
        v = self.fields.get(fn, [b""])[-1]
        return v if isinstance(v, bytes) else b""

    def str(self, fn: int) -> str:
        return self.bytes(fn).decode("utf-8", errors="replace")

    def msg(self, fn: int) -> "Msg | None":
        return Msg(self.bytes(fn)) if self.has(fn) else None

    def msgs(self, fn: int) -> list["Msg"]:
        return [Msg(v) for v in self.fields.get(fn, []) if isinstance(v, bytes)]


# CortexStep oneof payload field numbers.
STEP_VIEW_FILE = 14
STEP_USER_INPUT = 19
STEP_PLANNER_RESPONSE = 20
STEP_CHECKPOINT = 30
STEP_CODE_ACTION = 10

STATUS_DONE = 3

# TokenType values of TopLevelTokenGroup.type.
TOKEN_SYSTEM_PROMPT, TOKEN_TOOLS, TOKEN_RULES, TOKEN_MCP_TOOLS, TOKEN_SKILLS = 1, 2, 3, 4, 5
TOKEN_SUBAGENTS, TOKEN_CHAT_MESSAGES, TOKEN_WORKFLOWS, TOKEN_PLUGINS, TOKEN_FLOWS = 6, 7, 8, 9, 10

# CortexStepType names (exa.cortex_pb), used to parse "N: TYPE" chat item names.
STEP_TYPES = {
    "UNSPECIFIED": 0, "DUMMY": 1, "FINISH": 2, "PLAN_INPUT": 3, "MQUERY": 4, "CODE_ACTION": 5,
    "GIT_COMMIT": 6, "GREP_SEARCH": 7, "VIEW_FILE": 8, "LIST_DIRECTORY": 9, "COMPILE": 10,
    "VIEW_CODE_ITEM": 13, "USER_INPUT": 14, "PLANNER_RESPONSE": 15, "ERROR_MESSAGE": 17,
    "RUN_COMMAND": 21, "CHECKPOINT": 23, "PROPOSE_CODE": 24, "FIND": 25, "SUGGESTED_RESPONSES": 27,
    "COMMAND_STATUS": 28, "MEMORY": 29, "READ_URL_CONTENT": 31, "VIEW_CONTENT_CHUNK": 32,
    "SEARCH_WEB": 33, "RETRIEVE_MEMORY": 34, "MCP_TOOL": 38, "MANAGER_FEEDBACK": 39,
    "TOOL_CALL_PROPOSAL": 40, "TOOL_CALL_CHOICE": 41, "TRAJECTORY_CHOICE": 42, "CLIPBOARD": 45,
    "VIEW_FILE_OUTLINE": 47, "POST_PR_REVIEW": 49, "LIST_RESOURCES": 51, "READ_RESOURCE": 52,
    "LINT_DIFF": 53, "FIND_ALL_REFERENCES": 54, "BRAIN_UPDATE": 55, "OPEN_BROWSER_URL": 56,
    "RUN_EXTENSION_CODE": 57, "PROPOSAL_FEEDBACK": 59, "TRAJECTORY_SEARCH": 60,
    "EXECUTE_BROWSER_JAVASCRIPT": 61, "LIST_BROWSER_PAGES": 62, "CAPTURE_BROWSER_SCREENSHOT": 63,
    "CLICK_BROWSER_PIXEL": 64, "READ_TERMINAL": 65, "CAPTURE_BROWSER_CONSOLE_LOGS": 66,
    "READ_BROWSER_PAGE": 67, "BROWSER_GET_DOM": 68, "CODE_SEARCH": 73, "BROWSER_INPUT": 74,
    "BROWSER_MOVE_MOUSE": 75, "BROWSER_SELECT_OPTION": 76, "BROWSER_SCROLL_UP": 77,
    "BROWSER_SCROLL_DOWN": 78, "BROWSER_CLICK_ELEMENT": 79, "BROWSER_PRESS_KEY": 80,
    "TASK_BOUNDARY": 81, "NOTIFY_USER": 82, "CODE_ACKNOWLEDGEMENT": 83, "INTERNAL_SEARCH": 84,
    "BROWSER_SUBAGENT": 85, "FILE_CHANGE": 86, "MOVE": 87, "BROWSER_SCROLL": 88,
    "KNOWLEDGE_GENERATION": 89, "EPHEMERAL_MESSAGE": 90, "GENERATE_IMAGE": 91,
    "DELETE_DIRECTORY": 92, "COMPILE_APPLET": 93, "INSTALL_APPLET_DEPENDENCIES": 94,
    "INSTALL_APPLET_PACKAGE": 95, "BROWSER_RESIZE_WINDOW": 96, "BROWSER_DRAG_PIXEL_TO_PIXEL": 97,
    "CONVERSATION_HISTORY": 98, "KNOWLEDGE_ARTIFACTS": 99, "SEND_COMMAND_INPUT": 100,
    "SYSTEM_MESSAGE": 101, "WAIT": 102, "AGENCY_TOOL_CALL": 103, "CIDER_AGENT_DUMMY": 104,
    "BUILD_CLEANER": 105, "BLAZE_BUILD_TARGETS": 106, "BLAZE_TEST_TARGETS": 107,
    "SET_UP_FIREBASE": 108, "MOMA": 109, "RESTART_DEV_SERVER": 110, "DEPLOY_FIREBASE": 111,
    "SHELL_EXEC": 112, "BROWSER_MOUSE_WHEEL": 113, "LINT_APPLET": 114, "KI_INSERTION": 116,
    "RETRIEVE_CONTENT": 117, "CRITIQUE": 118, "FINDINGS": 119, "BROWSER_MOUSE_UP": 120,
    "BROWSER_MOUSE_DOWN": 121, "WORKSPACE_API": 122, "BROWSER_LIST_NETWORK_REQUESTS": 123,
    "BROWSER_GET_NETWORK_REQUEST": 124, "BROWSER_REFRESH_PAGE": 125, "EDIT_NOTEBOOK": 126,
    "INVOKE_SUBAGENT": 127, "WRITE_BLOB": 128, "READ_NOTEBOOK": 129, "PROPOSE_AI_COMMENTS": 130,
    "START_CODE_REVIEW": 131, "GENERIC": 132, "SET_UP_CLOUD_SQL": 133, "EXECUTE_NOTEBOOK": 134,
    "CLOUD_SQL_UPDATE_SCHEMA": 135, "RPC_ACTION": 136, "CLOUD_SQL_EXECUTE_SQL": 137,
    "ASK_QUESTION": 138, "DIRECTORY_RULES": 139, "TOOL_SEARCH": 140,
}
STEP_TYPE_NAMES = {v: k for k, v in STEP_TYPES.items()}

CAT_USER, CAT_AGENT, CAT_TOOL, CAT_CHECKPOINT, CAT_SYSTEM = 0, 1, 2, 3, 4

# --- formatting --------------------------------------------------------------


def fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        v = n / 1_000_000.0
        return f"{v:.0f}M" if v.is_integer() else f"{v:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000.0:.1f}k"
    return str(n)


def fmt_ctx_limit(n: int) -> str:
    return fmt_tok(n)


def go_div4(n: int) -> int:
    """Go's int division by 4 (truncates toward zero)."""
    return int(n / 4)


def shorten_path(uri: str) -> str:
    p = uri
    if p.startswith("file:"):
        parsed = urlparse(p)
        p = unquote(parsed.path)
        if len(p) > 2 and p[0] == "/" and p[2] == ":":
            p = p[1:]
    home = str(Path.home())
    p = p.replace("\\", "/")
    home = home.replace("\\", "/")
    if p.startswith(home):
        return "~" + p[len(home) :]
    return p


# --- stats (model.ContextModel.collectStats) ---------------------------------


def step_category(step_type: int) -> int:
    if step_type == 14:
        return CAT_USER
    if step_type == 15:
        return CAT_AGENT
    if step_type == 23:
        return CAT_CHECKPOINT
    if step_type in (0, 2, 101):
        return CAT_SYSTEM
    return CAT_TOOL


STEP_GENERIC = 140
GENERIC_TYPE = 132
ORIGINAL_STEP_TYPE_URL = "/gemini_coder.Step"


def packed_original_step(generic: Msg) -> bytes | None:
    """The typed step a GENERIC step wraps (rehydration.originalStepAny)."""
    result = generic.msg(2)
    if result is None:
        return None
    payload = result.msg(6)
    if payload is not None and payload.str(1).endswith(ORIGINAL_STEP_TYPE_URL):
        return payload.bytes(2)
    for entry in result.msgs(5):
        if entry.str(1) == "__original_cortex_step":
            value = entry.msg(2)
            if value is not None and value.str(1).endswith(ORIGINAL_STEP_TYPE_URL):
                return value.bytes(2)
    return None


def is_skill_file(path: str) -> bool:
    return path.replace("\\", "/").endswith("/SKILL.md")


class Step:
    def __init__(self, pos: int, payload: bytes, step_type: int, status: int, metadata: bytes | None, idx: int | None = None):
        self.pos = pos
        self.idx = idx if idx is not None else pos
        self.pb = Msg(payload)
        self.type = self.pb.int(1) if self.pb.has(1) else step_type
        self.status = self.pb.int(4) if self.pb.has(4) else status
        self.md = self.pb.msg(5) or Msg(metadata)
        self.view_file_override: Msg | None = None
        if self.type == GENERIC_TYPE:
            self.rehydrate()

    def rehydrate(self):
        """Turn a GENERIC tool step back into its typed step, like the CLI's rehydration.RehydrateStep."""
        generic = self.pb.msg(STEP_GENERIC)
        if generic is None:
            return
        original = packed_original_step(generic)
        if original is not None:
            self.pb = Msg(original)
            self.type = self.pb.int(1)
            self.md = self.pb.msg(5) or Msg(b"")
            return
        tc = self.md.msg(4)
        if tc is None or tc.str(2) not in ("view_file", "read_file"):
            return
        try:
            args = json.loads(tc.str(3) or "{}")
        except json.JSONDecodeError:
            return
        path = next((args[k] for k in ("AbsolutePath", "Path", "FilePath") if isinstance(args.get(k), str) and args[k]), "")
        if path:
            self.type = 8  # VIEW_FILE
            self.view_file_override = Msg(
                b"\x0a" + _varint(len(path.encode())) + path.encode() + (b"\x88\x01\x01" if is_skill_file(path) else b"")
            )

    def payload(self, fn: int) -> Msg | None:
        if fn == STEP_VIEW_FILE and self.view_file_override is not None:
            return self.view_file_override
        return self.pb.msg(fn)


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def estimate_step_tokens(step: Step) -> int:
    ui = step.payload(STEP_USER_INPUT)
    pr = step.payload(STEP_PLANNER_RESPONSE)
    if ui is not None:
        n = len(ui.bytes(2))  # user_response
    elif pr is not None:
        n = len(pr.bytes(1))  # response
    else:
        tc = step.md.msg(4)  # tool_call
        n = len(tc.bytes(3)) if tc else 0  # arguments_json
        out = step.md.int(23, signed32=True)  # tool_call_output_tokens
        if out > 0:
            return out
    if n == 0:
        return 0
    return max(1, go_div4(n))


def step_tokens(step: Step) -> int:
    usage = step.md.msg(9)  # model_usage
    if usage is not None:
        return usage.int(3)  # output_tokens
    return estimate_step_tokens(step)


def compaction_tokens(step: Step) -> int:
    for ri in reversed(step.md.msgs(28)):  # retry_infos
        usage = ri.msg(2)
        if usage is None:
            continue
        resp = usage.int(10)
        if resp:
            return resp
        out, thinking = usage.int(3), usage.int(9)
        return out - thinking if thinking < out else 0
    return 0


def checkpoint_summary_tokens(step: Step) -> int:
    t = compaction_tokens(step)
    if t:
        return t
    ck = step.payload(STEP_CHECKPOINT) or Msg(b"")
    return go_div4(len(ck.bytes(4)) + len(ck.bytes(5)) + len(ck.bytes(6)))


def checkpoint_newer_than_generation(steps: list[Step], chat_start: Msg | None) -> tuple[int, Step | None]:
    i = len(steps) - 1
    while i >= 0:
        s = steps[i]
        if s.payload(STEP_CHECKPOINT) is not None and s.status == STATUS_DONE:
            break
        i -= 1
    if i < 0:
        return -1, None
    for s in steps[i + 1 :]:
        if s.payload(STEP_PLANNER_RESPONSE) is not None and s.status == STATUS_DONE:
            return -1, None
    gen_ck = chat_start.int(2, signed32=True) if chat_start is not None else -1
    ck_idx = steps[i].payload(STEP_CHECKPOINT).int(1)
    if gen_ck >= ck_idx:
        return -1, None
    return i, steps[i]


def chat_tokens_by_category(items: list[Msg]) -> tuple[bool, list[int]]:
    out = [0, 0, 0, 0]  # user, agent, tool, system
    if not items:
        return False, out
    for it in items:
        left, sep, right = it.str(1).partition(": ")
        if not sep or not re.fullmatch(r"[+-]?[0-9]+", left) or right not in STEP_TYPES:
            return False, [0, 0, 0, 0]
        cat = step_category(STEP_TYPES[right])
        tok = it.int(3, signed32=True)
        if cat == CAT_USER:
            out[0] += tok
        elif cat in (CAT_AGENT, CAT_CHECKPOINT):
            out[1] += tok
        elif cat == CAT_TOOL:
            out[2] += tok
        else:
            out[3] += tok
    return True, out


def detect_system_files(home: str, workspace: str | None, app_dir: str) -> list[tuple[str, int]]:
    if not home:
        return []
    gemini = Path(home) / ".gemini"
    disp = "~/" + gemini.name
    found = []
    f = gemini / "GEMINI.md"
    if f.exists() and not f.is_dir():
        found.append(disp + "/GEMINI.md")
    for sub in ("skills", "rules", "agents", "global_workflows"):
        if (gemini / sub).is_dir():
            found.append(f"{disp}/{sub}/")
    if app_dir:
        for sub in ("rules", "skills", "agents", "global_workflows"):
            if (gemini / app_dir / sub).is_dir():
                found.append(f"{disp}/{app_dir}/{sub}/")
    if workspace:
        for root in (".agents", "_agents"):
            for sub in ("rules", "skills", "agents", "workflows"):
                if (Path(workspace) / root / sub).is_dir():
                    found.append(f"{root}/{sub}/")
            hooks = Path(workspace) / root / "hooks.json"
            if hooks.exists() and not hooks.is_dir():
                found.append(f"{root}/hooks.json")
    return [(p, 0) for p in found]


def _preview_text(text: str, max_len: int = 72) -> str:
    line = " ".join((text or "").split())
    if len(line) > max_len:
        return line[: max_len - 1].rstrip() + "…"
    return line


def _preview_path(path: str, max_len: int = 64) -> str:
    p = path.replace("\\", "/")
    if len(p) <= max_len:
        return p
    parts = [seg for seg in p.split("/") if seg]
    if len(parts) >= 2:
        tail = "/".join(parts[-2:])
        if len(tail) + 2 <= max_len:
            return "…/" + tail
        return "…" + parts[-1][-(max_len - 1) :]
    return "…" + p[-(max_len - 1) :]


def describe_step(step: Step) -> tuple[str, str]:
    """Human-friendly (label, detail) for a step, used by top bloat steps."""
    if step.type == 14:  # USER_INPUT
        ui = step.payload(STEP_USER_INPUT)
        return "User message", _preview_text(ui.str(2) if ui is not None else "")
    if step.type == 15:  # PLANNER_RESPONSE
        pr = step.payload(STEP_PLANNER_RESPONSE)
        if pr is not None:
            resp = pr.str(1)
            if resp.strip():
                return "Agent response", _preview_text(resp)
            tcs = [tc.str(2) for tc in pr.msgs(7) if tc.str(2)]
            if tcs:
                return "Agent tool call", _preview_text("→ " + ", ".join(dict.fromkeys(tcs)))
            if pr.str(3).strip():
                return "Agent thinking", _preview_text(pr.str(3))
        return "Agent response", ""
    if step.type == 23:  # CHECKPOINT
        ck = step.payload(STEP_CHECKPOINT)
        intent = ck.str(4) if ck is not None else ""
        if not intent and ck is not None:
            intent = f"steps {ck.int(11)}–{ck.int(12)}"
        return "Checkpoint", _preview_text(intent)
    tc = step.md.msg(4)
    if tc is not None and tc.str(2):
        name = tc.str(2)
        raw_args = tc.str(3)
        detail = ""
        if raw_args:
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                args = None
            if isinstance(args, dict):
                if name == "call_mcp_tool" and args.get("ServerName") and args.get("ToolName"):
                    detail = f"{args['ServerName']}/{args['ToolName']}"
                elif isinstance(args.get("toolSummary"), str) and args["toolSummary"].strip():
                    detail = args["toolSummary"].strip()
                else:
                    for key in ("Path", "AbsolutePath", "FilePath", "TargetFile", "SearchPath", "DirectoryPath"):
                        val = args.get(key)
                        if isinstance(val, str) and val.strip():
                            detail = _preview_path(shorten_path(val.strip()))
                            return name, detail
                    for key in ("CommandLine", "query", "Query", "Url", "URL", "Pattern", "pattern", "Prompt"):
                        val = args.get(key)
                        if isinstance(val, str) and val.strip():
                            detail = val.strip()
                            break
        return name, _preview_text(detail)
    fallback = STEP_TYPE_NAMES.get(step.type, f"STEP_{step.type}")
    return fallback.replace("_", " ").capitalize(), ""


def collect_top_steps(
    steps: list[Step],
    chat_items: list[Msg],
    chat_items_ok: bool,
    has_newer: bool,
    newer_pos: int,
    limit: int,
    max_items: int = 6,
) -> list[dict]:
    """Largest steps currently in context, preferring exact server-reported chat item tokens."""
    by_idx = {s.idx: s for s in steps}
    by_pos = {s.pos: s for s in steps}
    scored: list[tuple[int, int, str, str, str, bool]] = []
    if chat_items_ok and not has_newer:
        for it in chat_items:
            tok = it.int(3, signed32=True)
            if tok <= 0:
                continue
            left, sep, right = it.str(1).partition(": ")
            if not sep:
                continue
            idx = int(left)
            step = by_idx.get(idx) or by_pos.get(idx)
            if step is not None:
                label, detail = describe_step(step)
                stype = STEP_TYPE_NAMES.get(step.type, right)
            else:
                label, detail, stype = right.replace("_", " ").capitalize(), "", right
            scored.append((tok, idx, stype, label, detail, True))
    else:
        for pos, step in enumerate(steps):
            if has_newer and pos < newer_pos:
                continue
            if step.type == 23 and not has_newer:
                continue
            tok = checkpoint_summary_tokens(step) if (has_newer and pos == newer_pos) else step_tokens(step)
            if tok <= 0:
                continue
            label, detail = describe_step(step)
            stype = STEP_TYPE_NAMES.get(step.type, f"STEP_{step.type}")
            scored.append((tok, step.idx, stype, label, detail, False))

    scored.sort(key=lambda x: (-x[0], x[1]))
    return [
        {
            "step": idx,
            "type": stype,
            "label": label,
            "detail": detail,
            "tokens": tok,
            "pct": round(pct(tok, limit), 1),
            "exact": exact,
        }
        for tok, idx, stype, label, detail, exact in scored[:max_items]
    ]


def collect_stats(steps: list[Step], gen: Msg | None, limit: int) -> dict:
    st = {k: 0 for k in (
        "user", "agent", "tool", "checkpoint", "system_messages", "system_prompt", "system_tools",
        "system_overhead", "rules", "skills", "subagents", "legacy_workflows", "workflows",
        "plugins", "mcp_tools",
    )}
    st["has_breakdown"] = False
    st["active_checkpoint"] = -1
    checkpoints, knowledge, artifacts, skill_files = [], [], [], []
    seen_k, seen_a, seen_s = set(), set(), set()
    breakdown_items: dict[str, list[tuple[str, int]]] = {}
    chat_items: list[Msg] = []
    chat_items_ok = False

    chat = gen.msg(1) if gen is not None else None
    chat_start = chat.msg(9) if chat is not None else None
    newer_pos, newer_step = checkpoint_newer_than_generation(steps, chat_start)
    has_newer = newer_step is not None
    st["compacted"] = has_newer

    for pos, step in enumerate(steps):
        cat = step_category(step.type)
        tok = step_tokens(step)
        counted = 0 if has_newer and newer_pos > pos else tok
        if cat == CAT_USER:
            st["user"] += counted
        elif cat == CAT_AGENT:
            st["agent"] += counted
        elif cat == CAT_TOOL:
            st["tool"] += counted
        elif cat == CAT_CHECKPOINT:
            st["checkpoint"] += tok
            ck = step.payload(STEP_CHECKPOINT)
            if ck is not None:
                checkpoints.append({
                    "index": ck.int(1),
                    "start": ck.int(11),
                    "end": ck.int(12),
                    "intent": ck.str(4),
                })
        else:
            st["system_messages"] += counted

        ca = step.payload(STEP_CODE_ACTION)
        result = ca.msg(2) if ca is not None else None
        edit = result.msg(1) if result is not None else None
        if edit is not None:
            uri = edit.str(8)  # absolute_uri
            short = shorten_path(uri)
            if ca.int(21) and uri not in seen_a:  # is_artifact_file
                seen_a.add(uri)
                artifacts.append((short, tok))
            if ca.int(24) and uri not in seen_k:  # is_knowledge_file
                seen_k.add(uri)
                knowledge.append((short, tok))

        vf = step.payload(STEP_VIEW_FILE)
        if vf is not None and vf.int(17):  # is_skill_file
            uri = vf.str(1)
            if uri not in seen_s:
                seen_s.add(uri)
                skill_files.append((shorten_path(uri), tok))

    cwm = chat_start.msg(10) if chat_start is not None else None
    breakdown = cwm.msg(3) if cwm is not None else None
    if breakdown is not None:
        st["has_breakdown"] = True
        seen_prompt = seen_tools = False
        chat_tok = 0
        group_key_map = {
            TOKEN_TOOLS: "system_tools",
            TOKEN_RULES: "rules",
            TOKEN_MCP_TOOLS: "mcp_tools",
            TOKEN_SKILLS: "skills",
            TOKEN_SUBAGENTS: "subagents",
            TOKEN_WORKFLOWS: "legacy_workflows",
            TOKEN_PLUGINS: "plugins",
            TOKEN_FLOWS: "workflows",
        }
        for g in breakdown.msgs(1):
            gtype, gtok = g.int(2), g.int(4, signed32=True)
            if gtype == TOKEN_SYSTEM_PROMPT:
                extracted = 0
                for child in g.msgs(5):
                    name, ctok = child.str(1), child.int(3, signed32=True)
                    if name == "flows":
                        st["workflows"] += ctok
                        if ctok > 0:
                            breakdown_items.setdefault("workflows", []).append((name, ctok))
                    elif name == "skills":
                        st["skills"] += ctok
                        if ctok > 0:
                            breakdown_items.setdefault("skills", []).append((name, ctok))
                    elif name == "subagents":
                        st["subagents"] += ctok
                        if ctok > 0:
                            breakdown_items.setdefault("subagents", []).append((name, ctok))
                    else:
                        if name and ctok > 0:
                            breakdown_items.setdefault("system_prompt", []).append((name, ctok))
                        continue
                    extracted += ctok
                st["system_prompt"] = gtok - extracted
                seen_prompt = True
            elif gtype == TOKEN_CHAT_MESSAGES:
                chat_tok, chat_items = gtok, g.msgs(5)
            elif gtype in group_key_map:
                gkey = group_key_map[gtype]
                if gtype == TOKEN_TOOLS:
                    st["system_tools"] = gtok
                    seen_tools = True
                else:
                    st[gkey] += gtok
                for child in g.msgs(5):
                    name, ctok = child.str(1), child.int(3, signed32=True)
                    if name and ctok > 0:
                        breakdown_items.setdefault(gkey, []).append((name, ctok))

        if not seen_prompt and not seen_tools and chat_tok:
            usage = chat.msg(4)
            api_input = usage.int(2) + usage.int(5) if usage is not None else 0
            if chat_tok < api_input:
                st["system_overhead"] = api_input - chat_tok

        if chat_tok and not has_newer:
            ok, cats = chat_tokens_by_category(chat_items)
            chat_items_ok = ok
            if ok:
                st["user"], st["agent"], st["tool"], st["system_messages"] = cats
            else:
                est = st["user"] + st["agent"] + st["tool"]
                if est == 0:
                    st["agent"] = chat_tok
                else:
                    f = chat_tok / est
                    st["user"] = int(st["user"] * f)
                    st["agent"] = int(st["agent"] * f)
                    st["tool"] = int(st["tool"] * f)

    if chat_start is not None:
        st["active_checkpoint"] = chat_start.int(2, signed32=True)
    if has_newer:
        st["agent"] += checkpoint_summary_tokens(newer_step)
        st["active_checkpoint"] = newer_step.payload(STEP_CHECKPOINT).int(1)

    st["total"] = sum(st[k] for k in (
        "user", "agent", "tool", "system_messages", "system_prompt", "system_tools", "system_overhead",
        "rules", "skills", "subagents", "legacy_workflows", "workflows", "plugins", "mcp_tools",
    ))
    st["limit"] = limit
    st["checkpoints"] = checkpoints
    st["knowledge_files"] = knowledge
    st["artifact_files"] = artifacts
    st["skill_files"] = skill_files
    st["breakdown_items"] = {
        k: [{"name": name, "tokens": tok, "pct": round(pct(tok, limit), 1)} for name, tok in sorted(items, key=lambda x: (-x[1], x[0]))]
        for k, items in breakdown_items.items()
    }
    st["top_steps"] = collect_top_steps(steps, chat_items, chat_items_ok, has_newer, newer_pos, limit)
    return st


# --- rendering ---------------------------------------------------------------

CATEGORIES = [
    ("◉", "User messages", "user", True),
    ("◉", "Agent responses", "agent", True),
    ("◉", "Tool calls", "tool", True),
    ("⛁", "System prompt", "system_prompt", False),
    ("⛁", "System tools", "system_tools", False),
    ("⛁", "System overhead", "system_overhead", False),
    ("⛁", "Rules", "rules", False),
    ("⛁", "Skills", "skills", False),
    ("⛁", "Subagents", "subagents", False),
    ("⛁", "Legacy workflows", "legacy_workflows", False),
    ("⛁", "Workflows", "workflows", False),
    ("⛁", "Plugins", "plugins", False),
    ("⛁", "MCP tools", "mcp_tools", False),
    ("◉", "System messages", "system_messages", False),
]

GRID_COLORS = ["\x1b[90m", "\x1b[36m", "\x1b[35m", "\x1b[33m", "\x1b[34m", "\x1b[2m"]


def pct(n: int, limit: int) -> float:
    return n / limit * 100.0 if limit else 0.0


def stats_heading(st: dict) -> str:
    if st["compacted"]:
        return "Estimated after compaction · updates next turn"
    if st["has_breakdown"]:
        return "Token usage by category"
    return "Estimated usage (awaiting generation)"


def render_stats(st: dict, model: str) -> str:
    used, limit = st["total"], st["limit"]
    out = []
    if limit:
        out.append(f"{model} · {fmt_tok(used)}/{fmt_ctx_limit(limit)} tokens\n ({min(100.0, pct(used, limit)):.1f}%)\n")
    else:
        out.append(f"{model} · {fmt_tok(used)}/Unknown tokens\n")
    out.append(stats_heading(st) + "\n")
    for icon, name, key, always in CATEGORIES:
        tok = st[key]
        if always or tok:
            out.append(f"{icon} {name}: {fmt_tok(tok)} tokens ({pct(tok, limit):.1f}%)\n")
    free = limit - used if used < limit else 0
    out.append(f"□ Free space: {fmt_tok(free)} ({pct(free, limit):.1f}%)\n")
    if st["checkpoint"]:
        out.append(f"⊠ Checkpoint buffer: {fmt_tok(st['checkpoint'])} tokens (not counted in usage)\n")
    return "".join(out)


def grid_segments(st: dict) -> list[int]:
    """Token totals of the grid's five colored segments, in drawing order."""
    return [
        st["system_prompt"] + st["system_tools"] + st["system_overhead"],
        st["user"],
        st["agent"],
        st["tool"],
        sum(st[k] for k in ("rules", "skills", "subagents", "legacy_workflows", "workflows", "plugins", "mcp_tools")),
    ]


def render_grid(st: dict, width: int, rows: int, color: bool) -> list[str]:
    cols = max(10, width // 2)
    total_cells = max(1, rows) * cols
    limit = st["limit"]
    counts = [0 if not tok or not limit else max(1, int(tok / limit * total_cells)) for tok in grid_segments(st)]
    used = sum(counts)
    if used > total_cells:
        f = total_cells / used
        counts = [int(c * f) for c in counts]
    counts.append(total_cells - sum(counts))

    cells = []
    for i, n in enumerate(counts):
        glyph = "□" if i == 5 else "◉"
        cells.extend([f"{GRID_COLORS[i]}{glyph}\x1b[0m" if color else glyph] * n)
    return [" ".join(cells[r * cols : (r + 1) * cols]) for r in range(len(cells) // cols)]


def checkpoint_view(st: dict) -> dict | None:
    cks = st["checkpoints"]
    if not cks:
        return None
    active, historical = None, 0
    for ck in cks:
        if st["active_checkpoint"] >= 0 and ck["index"] == st["active_checkpoint"]:
            active = ck
        else:
            historical += 1
    if active is None:
        active, historical = cks[-1], len(cks) - 1
    text = active["intent"]
    if len(text.encode()) > 70:
        text = text.encode()[:67].decode("utf-8", errors="ignore") + "..."
    if not text:
        text = f"steps {active['start']}–{active['end']}"
    return {"count": len(cks), "active_number": active["index"] + 1, "active_text": text, "historical": historical}


def render_checkpoints(st: dict) -> str:
    view = checkpoint_view(st)
    if view is None:
        return ""
    out = [
        f"Checkpoints ({view['count']}) · /rewind\n",
        f"└ Checkpoint {view['active_number']} (active, in context): {view['active_text']}\n",
    ]
    if view["historical"]:
        out.append(f"  {view['historical']} historical checkpoint(s) (summarized, not in context)\n")
    return "".join(out)


def render_file_section(title: str, subtitle: str, items: list[tuple[str, int]]) -> str:
    if not items:
        return ""
    out = [f"\n{title} · {subtitle}\n"]
    for path, tok in items:
        out.append(f" └ {path}: {fmt_tok(tok)} tokens\n" if tok > 0 else f" └ {path}\n")
    return "".join(out)


def render_efficiency(eff: dict | None, limit: int, budget: int) -> str:
    if not eff:
        return ""
    parent = eff["parent"]
    sub = eff["subagents"]
    comb = eff["combined"]
    if comb["calls"] == 0 and sub["count"] == 0:
        return ""
    out = ["\nSession efficiency\n"]
    if eff["startup_overhead"] > 0:
        pct_s = f" ({eff['startup_overhead_pct']:.1f}%)" if limit else ""
        out.append(f" └ Startup tax: {fmt_tok(eff['startup_overhead'])} tokens/turn{pct_s}\n")
    if budget > 0 and limit and budget < limit and eff["budget_pct"] is not None:
        out.append(f" └ Trimming budget: {eff['budget_pct']:.1f}% of {fmt_tok(budget)}\n")
    if comb["cache_hit_pct"] is not None:
        out.append(
            f" └ Cache hit: {comb['cache_hit_pct']:.1f}% "
            f"({fmt_tok(comb['cache_read'])} / {fmt_tok(comb['total_input'])} input)\n"
        )
    out.append(
        f" └ Main chat: {parent['calls']} call(s) · {fmt_tok(parent['uncached_input'])} fresh · "
        f"{fmt_tok(parent['cache_read'])} cached · {fmt_tok(parent['output'])} out\n"
    )
    if sub["count"]:
        out.append(
            f" └ Subagents ({sub['count']}): {sub['calls']} call(s) · {fmt_tok(sub['uncached_input'])} fresh · "
            f"{fmt_tok(sub['cache_read'])} cached · {fmt_tok(sub['output'])} out\n"
        )
    if comb["thinking"] > 0 and comb["output"] > 0:
        think_pct = comb["thinking"] / comb["output"] * 100.0
        out.append(f" └ Output split: {fmt_tok(comb['thinking'])} think ({think_pct:.0f}%) · {fmt_tok(comb['response'])} resp\n")
    return "".join(out)


def render(
    st: dict,
    model: str,
    system_files: list[tuple[str, int]],
    term_width: int,
    color: bool,
    efficiency: dict | None = None,
    budget: int = 0,
) -> str:
    stats = render_stats(st, model)
    grid_width = max(20, (2 * term_width) // 5)
    if term_width >= 70 and term_width - grid_width - 6 >= 40:
        grid = render_grid(st, grid_width, max(3, stats.count("\n")), color)
        stat_lines = stats.rstrip("\n").split("\n")
        pad = max(10, grid_width // 2) * 2 - 1
        lines = []
        for i in range(max(len(grid), len(stat_lines))):
            g = grid[i] if i < len(grid) else " " * pad
            s = stat_lines[i] if i < len(stat_lines) else ""
            lines.append(f"{g}   {s}".rstrip())
        body = "\n".join(lines) + "\n"
    else:
        grid = render_grid(st, term_width if term_width >= 20 else 40, 3, color)
        body = stats + "\n" + "\n".join(grid) + "\n"

    parts = ["└ Context Usage\n", "\n", body]
    ck = render_checkpoints(st)
    if ck:
        parts += ["\n", ck]
    parts.append(render_efficiency(efficiency, st["limit"], budget))
    parts.append(render_file_section("Knowledge files", "/rules", st["knowledge_files"]))
    parts.append(render_file_section("Artifact files", "/artifact", st["artifact_files"]))
    parts.append(render_file_section("Skill files", "/skill", st["skill_files"]))
    parts.append(render_file_section("System files", "auto-loaded", system_files))
    parts.append("\nRelated: /artifact · /skill · /rewind")
    return "".join(parts)


# --- main --------------------------------------------------------------------


def _with_ro_db(db_path: Path, query_fn):
    resolved = db_path.resolve()

    def run(uri: str):
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            return query_fn(conn)
        finally:
            conn.close()

    try:
        return run(f"{resolved.as_uri()}?mode=ro")
    except sqlite3.OperationalError:
        wal = Path(f"{resolved}-wal")
        if not wal.exists() or wal.stat().st_size == 0:
            return run(f"{resolved.as_uri()}?mode=ro&immutable=1")
        # Active WAL without readable -shm (e.g. idle/checkpoint race or sandbox):
        # copy db + wal to an isolated temp dir so SQLite replays the WAL safely.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / resolved.name
            shutil.copy2(resolved, tmp_db)
            if wal.exists():
                shutil.copy2(wal, Path(f"{tmp_db}-wal"))
            return run(tmp_db.as_uri())


def _query_db(conn: sqlite3.Connection) -> tuple[list[Step], list[Msg]]:
    rows = conn.execute("SELECT idx, step_type, status, metadata, step_payload FROM steps ORDER BY idx").fetchall()
    steps = [Step(pos, r[4] or b"", r[1], r[2], r[3], idx=r[0]) for pos, r in enumerate(rows)]
    gen_rows = conn.execute("SELECT data FROM gen_metadata ORDER BY idx").fetchall()
    gens = [Msg(r[0]) for r in gen_rows if r[0]]
    return steps, gens


def load_with_generations(db_path: Path) -> tuple[list[Step], list[Msg]]:
    return _with_ro_db(db_path, _query_db)


def load(db_path: Path) -> tuple[list[Step], Msg | None]:
    steps, gens = load_with_generations(db_path)
    return steps, (gens[-1] if gens else None)


def build_timeline(gens: list[Msg]) -> list[dict]:
    """Per-call input growth, cache-miss spikes, and compaction drops for the SVG timeline."""
    points: list[dict] = []
    prev_total = 0
    call = 0
    for g in gens:
        chat = g.msg(1)
        usage = chat.msg(4) if chat is not None else None
        if usage is None:
            continue
        u_in, c_in = usage.int(2), usage.int(5)
        out, think, resp = usage.int(3), usage.int(9), usage.int(10)
        if not (u_in or c_in or out or think or resp):
            continue
        call += 1
        total_in = u_in + c_in
        compaction = prev_total > 0 and total_in < prev_total * 0.72
        cache_miss = call > 1 and not compaction and total_in > 0 and (
            c_in == 0 or (u_in > max(prev_total * 0.35, 10_000) and u_in > c_in)
        )
        points.append({
            "call": call,
            "input": total_in,
            "uncached": u_in,
            "cached": c_in,
            "output": out,
            "thinking": think,
            "response": resp if resp else max(0, out - think),
            "cache_miss": cache_miss,
            "compaction": compaction,
        })
        prev_total = total_in
    return points


def summarize_generations(gens: list[Msg]) -> dict:
    calls = uncached_in = cached_in = out_tok = thinking_tok = resp_tok = 0
    for g in gens:
        chat = g.msg(1)
        usage = chat.msg(4) if chat is not None else None
        if usage is None:
            continue
        u_in, c_in = usage.int(2), usage.int(5)
        out, think, resp = usage.int(3), usage.int(9), usage.int(10)
        if not (u_in or c_in or out or think or resp):
            continue
        calls += 1
        uncached_in += u_in
        cached_in += c_in
        out_tok += out
        thinking_tok += think
        resp_tok += resp if resp else max(0, out - think)
    total_in = uncached_in + cached_in
    hit_pct = round(cached_in / total_in * 100.0, 1) if total_in > 0 else None
    return {
        "calls": calls,
        "uncached_input": uncached_in,
        "cache_read": cached_in,
        "total_input": total_in,
        "output": out_tok,
        "thinking": thinking_tok,
        "response": resp_tok,
        "cache_hit_pct": hit_pct,
    }


def _query_subagent_links(conn: sqlite3.Connection, root_id: str) -> list[tuple[str, str, str, int]]:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    has_summaries = "conversation_summaries" in tables
    has_parents = "conversation_parents" in tables
    if not has_summaries and not has_parents:
        return []

    children: list[tuple[str, str, str, int]] = []
    seen = {root_id}
    queue: list[tuple[str, int]] = [(root_id, 0)]
    while queue:
        parent_id, depth = queue.pop(0)
        discovered: dict[str, tuple[str, str, int]] = {}
        if has_summaries:
            rows = conn.execute(
                "SELECT conversation_id, agent_name, title, nesting_depth "
                "FROM conversation_summaries WHERE parent_conversation_id = ? "
                "ORDER BY last_modified_time ASC",
                (parent_id,),
            ).fetchall()
            for cid, agent_name, title, n_depth in rows:
                if cid and cid not in seen:
                    discovered[cid] = (agent_name or "", title or "", n_depth or (depth + 1))
        if has_parents:
            rows = conn.execute(
                "SELECT conversation_id FROM conversation_parents WHERE parent_id = ?",
                (parent_id,),
            ).fetchall()
            for (cid,) in rows:
                if cid and cid not in seen and cid not in discovered:
                    agent_name, title, n_depth = "", "", depth + 1
                    if has_summaries:
                        meta = conn.execute(
                            "SELECT agent_name, title, nesting_depth FROM conversation_summaries WHERE conversation_id = ?",
                            (cid,),
                        ).fetchone()
                        if meta:
                            agent_name, title, n_depth = meta[0] or "", meta[1] or "", meta[2] or (depth + 1)
                    discovered[cid] = (agent_name, title, n_depth)
        for cid, (agent_name, title, n_depth) in discovered.items():
            seen.add(cid)
            children.append((cid, agent_name, title, n_depth))
            queue.append((cid, n_depth))
    return children


def find_subagents(conv_id: str, conv_dir: Path, summaries_db: Path | None, catalog: dict) -> list[dict]:
    if summaries_db is None and conv_dir.name == "conversations":
        candidate = conv_dir.parent / "conversation_summaries.db"
        if candidate.is_file():
            summaries_db = candidate
    if summaries_db is None or not summaries_db.is_file():
        return []
    try:
        links = _with_ro_db(summaries_db, lambda conn: _query_subagent_links(conn, conv_id))
    except sqlite3.Error:
        return []

    items = []
    for child_id, agent_name, title, depth in links:
        child_db = conv_dir / f"{child_id}.db"
        if not child_db.is_file():
            continue
        try:
            c_steps, c_gens = load_with_generations(child_db)
        except sqlite3.Error:
            continue
        c_last = c_gens[-1] if c_gens else None
        c_slug = model_id(c_last)
        c_cat = catalog.get(c_slug) or {}
        c_limit = int(c_cat.get("maxTokens") or 0) or context_limit(c_last)
        c_model = c_cat.get("displayName") or model_name(c_last)
        c_st = collect_stats(c_steps, c_last, c_limit)
        c_usage = summarize_generations(c_gens)
        items.append({
            "conversation_id": child_id,
            "agent_name": agent_name or "subagent",
            "title": title,
            "depth": depth,
            "model": c_model,
            "context_tokens": c_st["total"],
            "limit_tokens": c_limit,
            **c_usage,
        })
    return items


def build_efficiency(st: dict, parent_gens: list[Msg], subagents: list[dict], limit: int, budget: int) -> dict:
    startup_keys = (
        "system_prompt", "system_tools", "system_overhead", "rules", "skills",
        "subagents", "legacy_workflows", "workflows", "plugins", "mcp_tools",
    )
    startup = sum(st[k] for k in startup_keys)
    parent = summarize_generations(parent_gens)

    sub_calls = sum(s["calls"] for s in subagents)
    sub_uncached = sum(s["uncached_input"] for s in subagents)
    sub_cached = sum(s["cache_read"] for s in subagents)
    sub_total_in = sub_uncached + sub_cached
    sub_output = sum(s["output"] for s in subagents)
    sub_thinking = sum(s["thinking"] for s in subagents)
    sub_resp = sum(s["response"] for s in subagents)
    sub_hit = round(sub_cached / sub_total_in * 100.0, 1) if sub_total_in > 0 else None

    comb_uncached = parent["uncached_input"] + sub_uncached
    comb_cached = parent["cache_read"] + sub_cached
    comb_total_in = comb_uncached + comb_cached
    comb_hit = round(comb_cached / comb_total_in * 100.0, 1) if comb_total_in > 0 else None

    return {
        "startup_overhead": startup,
        "startup_overhead_pct": round(pct(startup, limit), 1),
        "budget_pct": round(pct(st["total"], budget), 1) if budget > 0 else None,
        "parent": parent,
        "subagents": {
            "count": len(subagents),
            "calls": sub_calls,
            "uncached_input": sub_uncached,
            "cache_read": sub_cached,
            "total_input": sub_total_in,
            "output": sub_output,
            "thinking": sub_thinking,
            "response": sub_resp,
            "cache_hit_pct": sub_hit,
            "items": subagents,
        },
        "combined": {
            "calls": parent["calls"] + sub_calls,
            "uncached_input": comb_uncached,
            "cache_read": comb_cached,
            "total_input": comb_total_in,
            "output": parent["output"] + sub_output,
            "thinking": parent["thinking"] + sub_thinking,
            "response": parent["response"] + sub_resp,
            "cache_hit_pct": comb_hit,
        },
    }


# Native context windows from the model catalog, which the CLI fetches from the server
# (ModelInfo.max_tokens) and never writes to disk. Matched by model ID prefix; the first
# match wins. Add a row when a new model family ships.
NATIVE_CONTEXT_WINDOWS = [
    ("claude-opus-4-6", 250_000),
    ("claude-sonnet-4-6", 250_000),
    ("claude-", 1_000_000),
    ("gpt-oss-", 131_072),
    ("gemini-", 1_048_576),
]

EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
WORD_LABELS = {"gpt": "GPT", "oss": "OSS"}


def model_id(gen: Msg | None) -> str:
    planner = gen.msg(3) if gen is not None else None
    return planner.str(28) if planner is not None else ""  # planner_config.model_name


def model_label(slug: str) -> str:
    """Catalog-style label from a model ID: gemini-3.8-flash-medium -> Gemini 3.8 Flash (Medium)."""
    parts = slug.split("-")
    effort = parts.pop().capitalize() if len(parts) > 1 and parts[-1] in EFFORT_LEVELS else ""
    words: list[str] = []
    for p in parts:
        if p.isdigit() and words and words[-1][-1:].isdigit():
            words[-1] += "." + p  # claude-opus-5-5 -> 5.5
        elif p in WORD_LABELS:
            words.append(WORD_LABELS[p])
        elif p[:1].isdigit():
            words.append(p.upper())  # 120b -> 120B
        else:
            words.append(p.capitalize())
    label = " ".join(words).replace("GPT OSS", "GPT-OSS")
    return f"{label} ({effort})" if effort else label


def model_name(gen: Msg | None) -> str:
    chat = gen.msg(1) if gen is not None else None
    if chat is not None and chat.str(21):  # model_display_name
        return chat.str(21)
    if model_id(gen):
        return model_label(model_id(gen))
    if chat is not None and chat.str(19):  # response_model
        return chat.str(19)
    return "Unknown Model"


def context_limit(gen: Msg | None) -> int:
    """The model's native window, like the CLI; else the request budget (max_context_tokens)."""
    slug = model_id(gen)
    for prefix, tokens in NATIVE_CONTEXT_WINDOWS:
        if slug.startswith(prefix):
            return tokens
    return request_budget(gen)


def request_budget(gen: Msg | None) -> int:
    chat = gen.msg(1) if gen is not None else None
    start = chat.msg(9) if chat is not None else None
    cwm = start.msg(10) if start is not None else None
    return cwm.int(4, signed32=True) if cwm is not None else 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Analyze Antigravity 2.0 conversation context usage.")
    parser.add_argument("--conversation-id", help="Conversation UUID (auto-detected if omitted)")
    parser.add_argument("--db", help="Path to a conversation .db file (e.g. one from ~/.gemini/antigravity-cli/conversations)")
    parser.add_argument("--workspace", help="Active workspace path", default=None)
    parser.add_argument("--limit", type=int, default=0, help="Context window token limit override")
    parser.add_argument("--app-dir", default="antigravity", help="App data folder under ~/.gemini (default: antigravity)")
    parser.add_argument("--width", type=int, default=100, help="Terminal width used for the grid layout")
    parser.add_argument("--color", action="store_true", help="Color the grid segments with ANSI escapes")
    parser.add_argument("--json", action="store_true", help="Output JSON data")
    parser.add_argument("--model-catalog", help='JSON file of {"<model id>": {"maxTokens": n, "displayName": "..."}} '
                        "from the app's live model catalog; overrides the built-in limits and labels")
    parser.add_argument("--summaries-db", help="Path to conversation_summaries.db for subagent aggregation")
    args = parser.parse_args()

    if args.db:
        db_path = Path(args.db).expanduser()
        conv_id = db_path.stem
    else:
        conv_dir = Path.home() / ".gemini" / "antigravity" / "conversations"
        conv_id = args.conversation_id
        if not conv_id:
            dbs = sorted(conv_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not dbs:
                raise SystemExit("No conversation databases found.")
            conv_id = dbs[0].stem
        db_path = conv_dir / f"{conv_id}.db"
    if not db_path.is_file():
        raise SystemExit(f"Conversation database not found: {db_path}")

    steps, gens = load_with_generations(db_path)
    gen = gens[-1] if gens else None
    catalog = {}
    if args.model_catalog:
        with open(args.model_catalog, encoding="utf-8") as fh:
            catalog = json.load(fh)
    catalog_entry = catalog.get(model_id(gen)) or {}
    limit = args.limit if args.limit > 0 else int(catalog_entry.get("maxTokens") or 0) or context_limit(gen)
    budget = request_budget(gen)
    st = collect_stats(steps, gen, limit)
    model = catalog_entry.get("displayName") or model_name(gen)
    system_files = detect_system_files(os.path.expanduser("~"), args.workspace, args.app_dir)
    summaries_db = Path(args.summaries_db).expanduser() if args.summaries_db else None
    subagents = find_subagents(conv_id, db_path.parent, summaries_db, catalog)
    efficiency = build_efficiency(st, gens, subagents, limit, budget)
    timeline = build_timeline(gens)
    text = render(st, model, system_files, args.width, False, efficiency, budget)

    if args.json:
        print(json.dumps({
            "conversation_id": conv_id,
            "model": model,
            "heading": stats_heading(st),
            "grid_segments": grid_segments(st),
            "checkpoint_view": checkpoint_view(st),
            "text": text,
            "model_id": model_id(gen),
            "request_budget_tokens": budget,
            "used_tokens": st["total"],
            "limit_tokens": limit,
            "used_pct": round(min(100.0, pct(st["total"], limit)), 1),
            "free_tokens": limit - st["total"] if st["total"] < limit else 0,
            "has_breakdown": st["has_breakdown"],
            "compacted": st["compacted"],
            "checkpoint_buffer": st["checkpoint"],
            "categories": [
                {
                    "icon": icon,
                    "name": name,
                    "key": key,
                    "tokens": st[key],
                    "pct": round(pct(st[key], limit), 1),
                    **({"items": st["breakdown_items"][key]} if st["breakdown_items"].get(key) else {}),
                }
                for icon, name, key, always in CATEGORIES
                if always or st[key]
            ],
            "efficiency": efficiency,
            "timeline": timeline,
            "top_steps": st["top_steps"],
            "active_checkpoint": st["active_checkpoint"],
            "checkpoints": st["checkpoints"],
            "knowledge_files": [{"path": p, "tokens": t} for p, t in st["knowledge_files"]],
            "artifact_files": [{"path": p, "tokens": t} for p, t in st["artifact_files"]],
            "skill_files": [{"path": p, "tokens": t} for p, t in st["skill_files"]],
            "system_files": [{"path": p} for p, _ in system_files],
        }, indent=2))
        return

    print(render(st, model, system_files, args.width, args.color, efficiency, budget))


if __name__ == "__main__":
    main()
