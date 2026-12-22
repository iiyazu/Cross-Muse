"""Transport-neutral bridge for a scoped native MCP host. It starts no provider or process.

The trusted host admits the real native turn and keeps the Hub DB outside the model workspace. It owns the
approved validator and its artifact allowlist, calling record_result after the real independently run command,
not from model input. Serialize workspace writes, validation and publication in that host. Expose only call()
through MCP; record_result(), the filesystem and SQLite are NOT agent tools.
"""
import json
import re
from pathlib import PurePosixPath

from . import db, milestone
from .tools import ToolError, tools_for, validate


class Binding:
    def __init__(self, conn, cfg, actor, room, turn_id, command, snapshot):
        self.conn, self.cfg, self.actor, self.room = conn, cfg, actor, room
        self.turn_id, self.command, self.snapshot = turn_id, command, snapshot

    def _bound(self):
        t = milestone._turn(self.conn, self.actor, self.room)
        if t["id"] != self.turn_id or t["adapter"] != "native_milestone":
            raise ToolError("invalid_dependency", "native MCP binding is not active for this turn")

    @staticmethod
    def _manifest(hashes):
        if not isinstance(hashes, dict) or not (1 <= len(hashes) <= 32):
            raise ToolError("invalid_dependency", "a scoped artifact manifest is required")
        for path, sha in hashes.items():
            if not isinstance(path, str) or "\\" in path or not isinstance(sha, str):
                raise ToolError("invalid_dependency", "invalid scoped artifact manifest")
            p = PurePosixPath(path)
            if p.is_absolute() or not p.name or ".." in p.parts or not re.fullmatch("[0-9a-f]{64}", sha):
                raise ToolError("invalid_dependency", "invalid scoped artifact manifest")
        return json.dumps(hashes, sort_keys=True)

    def record_result(self, exit_code, *, complete, hashes):
        """Called by the host, even on failure; interrupted or changed artifacts cannot release anything."""
        self._bound()
        complete = complete is True and type(exit_code) is int
        manifest = self._manifest(hashes) if complete else "{}"
        with db.tx(self.conn):
            self._bound()
            self.conn.execute("insert into native_milestone_receipts(turn_id,command,exit_code,complete,hashes)"
                              " values(?,?,?,?,?)", (self.turn_id, self.command,
                                                     exit_code if complete else None, int(complete), manifest))

    def _current_proof(self, args):
        latest = db.row(self.conn.execute("select * from native_milestone_receipts where turn_id=?"
                                          " and command=? order by id desc limit 1",
                                          (self.turn_id, self.command)))
        if (args.get("test") != self.command or not latest or not latest["complete"]
                or latest["exit_code"] != 0 or latest["hashes"] != self._manifest(self.snapshot())):
            raise ToolError("invalid_dependency", "latest exact validation must pass for the current artifacts")
        prior = db.row(self.conn.execute(
            "select hashes from milestone_artifacts where thread_id=? and producer=? and key=? and version=?",
            (self.room, self.actor, args.get("key"), args.get("version"))))
        if prior and prior["hashes"] != latest["hashes"]:
            raise ToolError("invalid_dependency", "published artifact manifests are immutable")

    def call(self, args):
        args = validate("xmuse_dependency", args, tools_for(self.cfg))
        if args["thread"] != self.room:
            raise ToolError("invalid_dependency", "native MCP binding only serves the current room")
        self._bound()
        return milestone.act(self.conn, self.actor, args, expected_turn=self.turn_id,
                             before_publish=self._current_proof)
