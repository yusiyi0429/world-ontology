"""Controlled protocol registration CLI (A1 control plane).

Runs only against an explicit owner DSN from the MIGRATION_DATABASE_URL
environment variable.  Every command executes in one transaction that first
asserts gov_control_plane_on() — the transaction GUC plus the session role
really being the database owner (migration 0018) — so the ordinary
application role cannot use this surface even if it learns the GUC names.
Any failure rolls back with no database modification.

Output is structured JSON on stdout; connection strings and credentials are
never printed.  All changes are recorded in gov_protocol_control_events.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import artifacts, canon, profile, protocol, world_context_pack_index
from .db import jsonable, set_write_capability


class ControlError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(code: str, message: str) -> None:
    raise ControlError(code, message)


def _connect() -> psycopg.Connection:
    url = os.environ.get("MIGRATION_DATABASE_URL", "").strip()
    if not url:
        _fail("CONTROL_PLANE_NOT_CONFIGURED",
              "MIGRATION_DATABASE_URL (database-owner DSN) is required.")
    conn = psycopg.connect(url, connect_timeout=10)
    conn.row_factory = dict_row
    return conn


def _begin(conn: psycopg.Connection, scope_id: str | None = None) -> None:
    """Open the control-plane session guards; must precede any protected SQL."""
    conn.execute("SELECT set_config('app.gov_control_plane', 'on', true)")
    set_write_capability(conn)
    if scope_id is not None:
        conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (scope_id,))
    row = conn.execute("SELECT gov_control_plane_on() AS ok").fetchone()
    if not row["ok"]:
        _fail("CONTROL_PLANE_NOT_AUTHORIZED",
              "The control plane requires the database owner role; the GUC alone is not sufficient.")


def _require_scope(conn: psycopg.Connection, scope_id: str, *, lock: bool = False) -> None:
    row = conn.execute("SELECT scope_id FROM gov_scopes WHERE scope_id=%s" + (" FOR UPDATE" if lock else ""),
                       (scope_id,)).fetchone()
    if row is None:
        _fail("SCOPE_NOT_FOUND", "The named scope does not exist.")


def _audit(conn: psycopg.Connection, scope_id: str, event_type: str, detail: dict[str, Any],
           actor: str) -> str:
    return str(conn.execute(
        "INSERT INTO gov_protocol_control_events (scope_id, event_type, detail, actor)"
        " VALUES (%s,%s,%s,%s) RETURNING event_id",
        (scope_id, event_type, Jsonb(detail), actor),
    ).fetchone()["event_id"])


def _load_strict_json(path: str) -> Any:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        _fail("INVALID_REQUEST", f"cannot read {path}: {exc.__class__.__name__}")
    try:
        return canon.load_json_strict(text)
    except ValueError as exc:
        _fail("INVALID_REQUEST", f"{path}: {exc}")


def _claim_profile(conn: psycopg.Connection, scope_id: str, core: Any) -> bool:
    """Refuse a profile identity already installed anywhere with other content; True if this scope already has it.
    Needs control-plane visibility across scopes."""
    # Serialize concurrent installs of the same profile identity across scopes:
    # two owner transactions must not both read "absent" and commit different
    # content for one (profile_id, revision).
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                 (f"{core.profile_id}@{core.revision}",))
    existing = conn.execute(
        "SELECT scope_id, canonical_hash FROM gov_method_profile_revisions"
        " WHERE profile_id=%s AND revision=%s",
        (core.profile_id, core.revision),
    ).fetchall()
    for row in existing:
        if row["canonical_hash"] != core.canonical_hash:
            _fail("PROFILE_CONTENT_CONFLICT",
                  f"(profile_id, revision) already installed in scope {row['scope_id']} "
                  "with different content; a revision is immutable once installed.")
    return any(str(row["scope_id"]) == scope_id for row in existing)


def _insert_profile(conn: psycopg.Connection, scope_id: str, core: Any, actor: str, reason: str) -> None:
    conn.execute(
        """INSERT INTO gov_method_profile_revisions
           (scope_id, profile_id, revision, schema_version, canonical_hash,
            action_contract_ref, record_origin, experimental, content,
            installed_by, install_reason)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (scope_id, core.profile_id, core.revision, core.profile_core_schema_version,
         core.canonical_hash, Jsonb(core.action_contract_ref.model_dump(mode="json")),
         core.record_origin, core.experimental,
         Jsonb(core.model_dump(mode="json")), actor, reason),
    )


# ------------------------------------------------------------------ commands


def install_profile(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    if args.profile_json:
        data = _load_strict_json(args.profile_json)
    else:
        # Default: the frozen profile-core fixture bundled with the package
        # (hash-pinned, offline; no external paths are consulted).
        data = canon.load_json_strict(artifacts.profile_core_bytes().decode("utf-8"))
    schema = data.get("profile_core_schema_version") if isinstance(data, dict) else None
    retired = protocol.RETIRED_PROFILE_SCHEMAS.get(schema) if isinstance(schema, str) else None
    if retired:
        _fail("PROTOCOL_NOT_SUPPORTED", protocol.RETIRED_PROTOCOL_CONTRACTS[retired])
    try:
        core = profile.validate_profile_core(data)
    except Exception as exc:
        _fail("PROFILE_CONTENT_CONFLICT", f"profile rejected by strict validation: {exc}")
    if args.contract_file:
        contract_bytes = Path(args.contract_file).read_bytes()
    else:
        contract_bytes = artifacts.contract_a_bytes()
    contract_sha = hashlib.sha256(contract_bytes).hexdigest()
    if contract_sha != core.action_contract_ref.content_sha256:
        _fail("PROFILE_CONTENT_CONFLICT",
              "action_contract_ref.content_sha256 does not match the supplied contract file bytes.")
    from . import world_v02_profile, world_v03_profile
    world_profile = {world_v02_profile.SCHEMA_VERSION: world_v02_profile,
                     world_v03_profile.SCHEMA_VERSION: world_v03_profile}.get(core.profile_core_schema_version)
    pinned_sha = (world_profile.CONTRACT_SHA256 if world_profile is not None
                  else profile.CONTRACT_A_MAIN_CONTRACT_SHA256)
    if core.action_contract_ref.content_sha256 != pinned_sha:
        _fail("PROFILE_CONTENT_CONFLICT",
              "The compiled world.contract-a/0.1 support is bound to the pinned main-contract "
              "SHA256; changed contract bytes require a new contract revision.")
    if world_profile is not None:
        if not args.world_registry_file:
            _fail("PROFILE_CONTENT_CONFLICT",
                  "World profiles require --world-registry-file to verify world_registry_ref.")
        registry_sha = hashlib.sha256(Path(args.world_registry_file).read_bytes()).hexdigest()
        if registry_sha != core.world_registry_ref.content_sha256 or registry_sha != world_profile.REGISTRY_SHA256:
            _fail("PROFILE_CONTENT_CONFLICT",
                  "world_registry_ref.content_sha256 does not match the supplied registry bytes or the compiled pin.")
    scope_id = args.scope_id
    _begin(conn)  # cross-scope conflict check needs control-plane visibility
    present = _claim_profile(conn, scope_id, core)
    conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (scope_id,))
    _require_scope(conn, scope_id)
    if present:
        _audit(conn, scope_id, "install_profile_noop", {
            "profile_id": core.profile_id, "revision": core.revision,
            "canonical_hash": core.canonical_hash, "reason": "identical content already installed",
        }, args.actor)
        return {"installed": False, "already_installed": True, "profile_id": core.profile_id,
                "revision": core.revision, "canonical_hash": core.canonical_hash}
    _insert_profile(conn, scope_id, core, args.actor, args.reason)
    _audit(conn, scope_id, "install_profile", {
        "profile_id": core.profile_id, "revision": core.revision,
        "canonical_hash": core.canonical_hash,
        "action_contract_sha256": contract_sha, "reason": args.reason,
    }, args.actor)
    return {"installed": True, "profile_id": core.profile_id, "revision": core.revision,
            "canonical_hash": core.canonical_hash}


def _append_policy(conn: psycopg.Connection, scope_id: str, domain_id: str | None,
                   content: protocol.PolicyContent, actor: str, reason: str) -> int:
    """Append the next creation policy for the scope (domain_id None) or a domain; returns its policy_seq."""
    installed = protocol.installed_profile(conn, scope_id, content.default_profile_ref.profile_id,
                                           content.default_profile_ref.revision)
    if installed is None:
        _fail("METHOD_PROFILE_UNSUPPORTED",
              "default_profile_ref must name a profile revision already installed in this scope.")
    implied = profile.implied_protocol(installed["schema_version"], installed["content"])
    if implied != (content.default_protocol, content.default_contract_version):
        _fail("PROFILE_CONTENT_CONFLICT",
              "default_profile_ref does not semantically belong to the policy's protocol/version.")
    if (content.default_protocol, content.default_contract_version) not in protocol.SUPPORTED_PROTOCOL_CONTRACTS:
        _fail("PROTOCOL_NOT_SUPPORTED",
              "The policy names a protocol/contract version this runtime does not implement.")
    if domain_id is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(policy_seq), 0) + 1 AS seq FROM gov_protocol_policies"
            " WHERE scope_id=%s AND domain_id IS NULL", (scope_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(MAX(policy_seq), 0) + 1 AS seq FROM gov_protocol_policies"
            " WHERE scope_id=%s AND domain_id=%s", (scope_id, domain_id),
        ).fetchone()
    seq = row["seq"]
    conn.execute(
        "INSERT INTO gov_protocol_policies (scope_id, domain_id, policy_seq, content, recorded_by, reason)"
        " VALUES (%s,%s,%s,%s,%s,%s)",
        (scope_id, domain_id, seq, Jsonb(content.model_dump(mode="json")), actor, reason),
    )
    return seq


def install_policy(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    try:
        content = protocol.PolicyContent.model_validate(_load_strict_json(args.content_json))
    except Exception as exc:
        _fail("INVALID_REQUEST", f"policy content rejected: {exc}")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    if args.domain_id is not None:
        row = conn.execute(
            "SELECT domain_id FROM gov_domains WHERE scope_id=%s AND domain_id=%s",
            (scope_id, args.domain_id),
        ).fetchone()
        if row is None:
            _fail("DOMAIN_NOT_FOUND", "The named domain does not exist in this scope.")
    seq = _append_policy(conn, scope_id, args.domain_id, content, args.actor, args.reason)
    _audit(conn, scope_id, "install_policy", {
        "domain_id": args.domain_id, "policy_seq": seq,
        "default_protocol": content.default_protocol,
        "default_contract_version": content.default_contract_version,
        "reason": args.reason,
    }, args.actor)
    return {"installed": True, "scope_id": scope_id, "domain_id": args.domain_id, "policy_seq": seq}


def _check_action_roles(conn: psycopg.Connection, action_roles: dict[str, Any]) -> None:
    # The roles an assignment may carry are the database's own role constraint.
    definition = conn.execute(
        "SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint"
        " WHERE conrelid='gov_role_assignments'::regclass AND conname='ck_gov_assignment_role'").fetchone()["d"]
    known = set(re.findall(r"'([A-Z_]+)'", definition))
    for action, roles in action_roles.items():
        if (not action or not isinstance(roles, list) or not roles
                or any(not isinstance(role, str) or role not in known for role in roles)
                or len(set(roles)) != len(roles)):
            _fail("INVALID_REQUEST", f"action {action!r} needs a non-empty list of distinct known roles.")


def _append_activation_policy(conn: psycopg.Connection, scope_id: str, domain_id: str,
                              content: dict[str, Any]) -> tuple[Any, int]:
    """Append the domain's next activation policy revision; returns (policy_id, policy_seq)."""
    current = conn.execute(
        "SELECT policy_id, policy_seq FROM gov_activation_policies WHERE scope_id=%s AND domain_id=%s"
        " ORDER BY policy_seq DESC LIMIT 1", (scope_id, domain_id)).fetchone()
    policy_id = current["policy_id"] if current else uuid4()
    seq = current["policy_seq"] + 1 if current else 1
    conn.execute(
        "INSERT INTO gov_activation_policies (scope_id, domain_id, policy_id, policy_seq, content)"
        " VALUES (%s,%s,%s,%s,%s)", (scope_id, domain_id, policy_id, seq, Jsonb(content)))
    return policy_id, seq


def install_activation_policy(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Install a domain's activation policy (action type -> allowed roles) as a new policy revision.

    The whole content is replaced, as every policy revision is.  Advancing the scope's
    auth_epoch before the insert locks the scope row, so the change serializes
    with in-flight authorized transactions exactly like a revocation; any failure,
    including one raised by the database after the epoch moved, rolls all of it back.
    """
    content = _load_strict_json(args.content_json)
    action_roles = content.get("action_roles") if isinstance(content, dict) else None
    if not isinstance(action_roles, dict) or not action_roles:
        _fail("INVALID_REQUEST", "activation policy content needs a non-empty action_roles object.")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    if conn.execute("SELECT 1 FROM gov_domains WHERE scope_id=%s AND domain_id=%s",
                    (scope_id, args.domain_id)).fetchone() is None:
        _fail("DOMAIN_NOT_FOUND", "The named domain does not exist in this scope.")
    _check_action_roles(conn, action_roles)
    epoch = conn.execute("UPDATE gov_scopes SET auth_epoch=auth_epoch+1 WHERE scope_id=%s RETURNING auth_epoch",
                         (scope_id,)).fetchone()["auth_epoch"]
    policy_id, seq = _append_activation_policy(conn, scope_id, args.domain_id, content)
    _audit(conn, scope_id, "install_activation_policy", {
        "domain_id": args.domain_id, "policy_id": str(policy_id), "policy_seq": seq, "auth_epoch": epoch,
        "content_sha256": canon.digest(content), "actions": sorted(action_roles), "reason": args.reason,
    }, args.actor)
    return {"installed": True, "scope_id": scope_id, "domain_id": args.domain_id, "policy_id": policy_id,
            "policy_seq": seq, "auth_epoch": epoch}


def _append_registry(conn: psycopg.Connection, scope_id: str, protocol_id: str, contract_version: str,
                     content: protocol.RegistryContent, actor: str) -> int:
    """Append the protocol's next support registry entry; registry_seq runs per protocol. Returns it."""
    row = conn.execute(
        "SELECT COALESCE(MAX(registry_seq), 0) + 1 AS seq FROM gov_protocol_support_registry"
        " WHERE scope_id=%s AND protocol_id=%s", (scope_id, protocol_id),
    ).fetchone()
    seq = row["seq"]
    conn.execute(
        """INSERT INTO gov_protocol_support_registry
           (scope_id, protocol_id, contract_version, registry_seq, content, recorded_by)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (scope_id, protocol_id, contract_version, seq, Jsonb(content.model_dump(mode="json")), actor),
    )
    return seq


def set_registry(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    try:
        content = protocol.RegistryContent.model_validate(_load_strict_json(args.content_json))
    except Exception as exc:
        _fail("INVALID_REQUEST", f"registry content rejected: {exc}")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    seq = _append_registry(conn, scope_id, args.protocol_id, args.contract_version, content, args.actor)
    compiled = (args.protocol_id, args.contract_version) in protocol.SUPPORTED_PROTOCOL_CONTRACTS
    _audit(conn, scope_id, "set_registry", {
        "protocol_id": args.protocol_id, "contract_version": args.contract_version,
        "registry_seq": seq, "compiled_support": compiled, "reason": args.reason,
    }, args.actor)
    return {"installed": True, "scope_id": scope_id, "protocol_id": args.protocol_id,
            "contract_version": args.contract_version, "registry_seq": seq,
            "compiled_support": compiled,
            "note": None if compiled else
                    "Registered, but this runtime build does not implement the pair for writes; every write gate rejects it."}


def freeze_writes(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Kill switch: append a registry entry disabling create/write/evidence upload.

    Reads and historical receipt replay are unaffected.  For the per-version
    protocols (world.method, world) --contract-version freezes that one
    version only; without it every registered version of the protocol is frozen.
    """
    scope_id = args.scope_id
    contract_version = args.contract_version
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    current = protocol.current_registry(conn, scope_id, args.protocol_id)
    if current is None:
        _fail("PROTOCOL_NOT_SUPPORTED", "No registry entry exists for this protocol in the scope.")
    # A protocol-wide kill switch must freeze every installed version of a
    # per-version protocol (the gates read the latest row per contract_version).
    # Append revocations; never let the per-version reader revive an older row.
    if args.protocol_id in ("world.method", "world"):
        if contract_version is None:
            versions = conn.execute("""SELECT DISTINCT ON (contract_version) * FROM gov_protocol_support_registry
                WHERE scope_id=%s AND protocol_id=%s ORDER BY contract_version,registry_seq DESC""",
                (scope_id, args.protocol_id)).fetchall()
        else:
            target = protocol.current_registry(conn, scope_id, args.protocol_id, contract_version)
            if target is None:
                _fail("PROTOCOL_NOT_SUPPORTED", "No registry entry exists for this contract version in the scope.")
            versions = [target]
        # registry_seq is unique per (scope, protocol), so continue from the protocol-wide latest row.
        seq = int(current["registry_seq"])
        for row in versions:
            seq += 1
            content = {**row["content"], "can_write": False, "can_create": False, "evidence_upload": False,
                       "notes": f"Writes frozen by control plane: {args.reason}"}
            validated = protocol.RegistryContent.model_validate(content)
            conn.execute("""INSERT INTO gov_protocol_support_registry
                (scope_id,protocol_id,contract_version,registry_seq,content,recorded_by) VALUES(%s,%s,%s,%s,%s,%s)""",
                (scope_id,args.protocol_id,row["contract_version"],seq,Jsonb(validated.model_dump(mode="json")),args.actor))
            detail = {"protocol_id": args.protocol_id, "contract_version": row["contract_version"],
                      "registry_seq": seq, "reason": args.reason}
            if contract_version is not None:
                detail["requested_contract_version"] = contract_version
            _audit(conn, scope_id, "freeze_writes", detail, args.actor)
        return {"frozen": True, "scope_id": scope_id, "protocol_id": args.protocol_id,
                "contract_version": contract_version or current["contract_version"], "registry_seq": seq,
                "versions": [r["contract_version"] for r in versions]}
    if contract_version is not None and contract_version != current["contract_version"]:
        _fail("PROTOCOL_NOT_SUPPORTED", "The protocol's current registry entry is for another contract version.")
    content = dict(current["content"])
    content.update({"can_write": False, "can_create": False, "evidence_upload": False,
                    "notes": f"Writes frozen by control plane: {args.reason}"})
    try:
        validated = protocol.RegistryContent.model_validate(content)
    except Exception as exc:
        _fail("INVALID_REQUEST", f"frozen registry content rejected: {exc}")
    seq = int(current["registry_seq"]) + 1
    conn.execute(
        """INSERT INTO gov_protocol_support_registry
           (scope_id, protocol_id, contract_version, registry_seq, content, recorded_by)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (scope_id, args.protocol_id, current["contract_version"], seq,
         Jsonb(validated.model_dump(mode="json")), args.actor),
    )
    _audit(conn, scope_id, "freeze_writes", {
        "protocol_id": args.protocol_id, "contract_version": current["contract_version"],
        "registry_seq": seq, "reason": args.reason,
    }, args.actor)
    return {"frozen": True, "scope_id": scope_id, "protocol_id": args.protocol_id,
            "contract_version": current["contract_version"], "registry_seq": seq,
            "note": "Reads and receipt replay remain available; new writes and uploads are rejected."}


def register_sentinel(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Create a ProtocolSentinel object bound to an installed profile.

    A sentinel carries no business semantics; it exists so Contract-A bindings
    and read support can be exercised without fabricating business success.
    """
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    row = conn.execute(
        "SELECT domain_id FROM gov_domains WHERE scope_id=%s AND domain_id=%s",
        (scope_id, args.domain_id),
    ).fetchone()
    if row is None:
        _fail("DOMAIN_NOT_FOUND", "The named domain does not exist in this scope.")
    installed = protocol.installed_profile(conn, scope_id, args.profile_id, args.profile_revision)
    if installed is None:
        _fail("METHOD_PROFILE_UNSUPPORTED", "The named profile revision is not installed in this scope.")
    if (args.protocol_id, args.contract_version) not in protocol.SUPPORTED_PROTOCOL_CONTRACTS:
        _fail("PROTOCOL_NOT_SUPPORTED", "The protocol/contract version pair is not implemented.")
    implied = profile.implied_protocol(installed["schema_version"], installed["content"])
    if implied != (args.protocol_id, args.contract_version):
        _fail("PROFILE_CONTENT_CONFLICT",
              "The named profile does not semantically belong to the requested protocol/version.")
    object_id = str(uuid4())
    conn.execute(
        "INSERT INTO gov_objects(object_id,scope_id,domain_id,object_type,lifecycle_status)"
        " VALUES (%s,%s,%s,'ProtocolSentinel','recorded')",
        (object_id, scope_id, args.domain_id),
    )
    binding_id = protocol.insert_binding(
        conn, scope_id, object_id,
        {"protocol_id": args.protocol_id, "contract_version": args.contract_version,
         "profile_id": installed["profile_id"], "profile_revision": installed["revision"],
         "profile_canonical_hash": installed["canonical_hash"], "record_origin": "synthetic"},
        registered_by=args.actor,
        detail={"sentinel": True, "reason": args.reason},
    )
    _audit(conn, scope_id, "register_sentinel", {
        "object_id": object_id, "protocol_id": args.protocol_id,
        "contract_version": args.contract_version, "profile_id": args.profile_id,
        "profile_revision": args.profile_revision, "reason": args.reason,
    }, args.actor)
    return {"registered": True, "object_id": object_id, "binding_id": binding_id,
            "protocol_id": args.protocol_id, "contract_version": args.contract_version}


def backfill_legacy(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Explicit legacy backfill for one scope (e.g. after a restore).

    Only objects without any binding are bound; already-bound objects are
    never rebound (the 0018 insert gate also rejects it).  Idempotent.
    """
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    conn.execute(
        """INSERT INTO gov_method_profile_revisions
           (scope_id, profile_id, revision, schema_version, canonical_hash,
            action_contract_ref, record_origin, experimental, content,
            installed_by, install_reason)
           VALUES (%s,%s,%s,%s,%s,NULL,'legacy',false,%s,%s,%s)
           ON CONFLICT (scope_id, profile_id, revision) DO NOTHING""",
        (scope_id, profile.LEGACY_PROFILE_ID, profile.LEGACY_PROFILE_REVISION,
         "world.legacy-interpretation-record/0.2", profile.LEGACY_PROFILE_CANONICAL_HASH,
         Jsonb(profile.LEGACY_PROFILE_CONTENT), args.actor, args.reason),
    )
    conn.execute(
        """INSERT INTO gov_protocol_policies
           (scope_id, domain_id, policy_seq, content, recorded_by, reason)
           SELECT %s, NULL, 1, %s, %s, %s
           WHERE NOT EXISTS (SELECT 1 FROM gov_protocol_policies
                             WHERE scope_id=%s AND domain_id IS NULL)""",
        (scope_id, Jsonb(profile.LEGACY_SCOPE_POLICY_CONTENT), args.actor, args.reason, scope_id),
    )
    for protocol_id, contract_version, content in (
            (profile.LEGACY_PROTOCOL_ID, profile.LEGACY_CONTRACT_VERSION,
             profile.LEGACY_REGISTRY_CONTENT),
            (profile.CONTRACT_A_PROTOCOL_ID, profile.CONTRACT_A_CONTRACT_VERSION,
             profile.CONTRACT_A_REGISTRY_CONTENT)):
        conn.execute(
            """INSERT INTO gov_protocol_support_registry
               (scope_id, protocol_id, contract_version, registry_seq, content, recorded_by)
               VALUES (%s,%s,%s,1,%s,%s)
               ON CONFLICT (scope_id, protocol_id, registry_seq) DO NOTHING""",
            (scope_id, protocol_id, contract_version, Jsonb(content), args.actor),
        )
    unbound = conn.execute(
        """SELECT o.object_id FROM gov_objects o
           WHERE o.scope_id=%s AND NOT EXISTS (
               SELECT 1 FROM gov_object_protocol_bindings b
               WHERE b.scope_id=o.scope_id AND b.object_id=o.object_id)
           ORDER BY o.object_id""",
        (scope_id,),
    ).fetchall()
    for row in unbound:
        protocol.insert_binding(
            conn, scope_id, str(row["object_id"]),
            {"protocol_id": profile.LEGACY_PROTOCOL_ID,
             "contract_version": profile.LEGACY_CONTRACT_VERSION,
             "profile_id": profile.LEGACY_PROFILE_ID,
             "profile_revision": profile.LEGACY_PROFILE_REVISION,
             "profile_canonical_hash": profile.LEGACY_PROFILE_CANONICAL_HASH,
             "record_origin": "legacy"},
            registered_by=args.actor,
            detail={"registration": "legacy_backfill", "reason": args.reason},
        )
    _audit(conn, scope_id, "backfill_legacy", {
        "kind": "legacy_registration", "source": "control-cli",
        "object_bindings_inserted": len(unbound),
        "unbound_object_ids": [str(row["object_id"]) for row in unbound],
        "reason": args.reason,
    }, args.actor)
    return {"backfilled": len(unbound), "scope_id": scope_id}


def upgrade_world(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """把一个 world/0.2 的 scope 原地升级到 0.3（契约 0.3 第 1.1 节、第 19.2 节决 0.3-7，ADR-0011 决定 2）。

    一个事务：先推进 auth_epoch 锁住 scope，与在途的已授权事务串行，盘点之后到提交之前没有新写入；任何一步失败全部回滚。
    1. 装 0.3 的 profile（核随包登记的字节与钉定）与 0.3 的支持登记，材料都随包（world_v03_upgrade），不带文件参数；
    2. 已有的创建策略（scope 级与各域级）默认契约改成 0.3；有激活策略的域换上 0.3 的一版；
    3. 每个绑定在 0.2 的 world 对象追加绑定到 0.3（binding_version 加一）；已在 0.3 的跳过，0.1 的不动，只计数；
    4. 0.2 的支持登记照旧列出动作，只关掉写开关；
    5. 记一条控制面事件 upgrade_world，内容即输出（计数与各步装了什么）。
    只升级 0.2 的 scope：创建策略须都默认 world/0.2，0.2 的支持登记须在；升级过的（有 upgrade_world 事件）拒绝，
    WORLD_ALREADY_UPGRADED。--dry-run 做同样的检查与计算、不写库，另列每个对象会映射成什么。
    """
    from . import world_v03_profile, world_v03_registry, world_v03_upgrade as upgrade
    v02, v03 = upgrade.V02, upgrade.V03
    if args.to != v03:
        _fail("PROTOCOL_NOT_SUPPORTED", f"upgrade-world upgrades a scope to {v03} only.")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    done = conn.execute(
        """SELECT event_id, recorded_at FROM gov_protocol_control_events
            WHERE scope_id=%s AND event_type='upgrade_world' AND detail->>'to'=%s
            ORDER BY recorded_at LIMIT 1""", (scope_id, v03)).fetchone()
    if done is not None:
        _fail("WORLD_ALREADY_UPGRADED", f"The scope was upgraded to {v03} by control event {done['event_id']} at "
                                        f"{done['recorded_at'].isoformat()}; an upgrade is not repeated.")
    # 已有的创建策略：scope 级与各域级各取最新一条（同 protocol.creation_policy 的取法）。
    policies = conn.execute(
        """SELECT DISTINCT ON (domain_id) domain_id, content FROM gov_protocol_policies WHERE scope_id=%s
            ORDER BY domain_id NULLS FIRST, policy_seq DESC, recorded_at DESC, policy_row_id DESC""",
        (scope_id,)).fetchall()
    defaults = sorted({f"{row['content'].get('default_protocol')} {row['content'].get('default_contract_version')}"
                       for row in policies})
    if defaults != [f"world {v02}"]:
        _fail("PROTOCOL_NOT_SUPPORTED", f"upgrade-world upgrades a {v02} scope; every creation policy must default "
                                        f"to {v02} (found: {', '.join(defaults) or 'none'}).")
    support_02 = protocol.current_registry(conn, scope_id, "world", v02)
    if support_02 is None:
        _fail("PROTOCOL_NOT_SUPPORTED", f"The scope has no {v02} support registry entry.")
    try:
        world_v03_registry.registry_bytes()  # 随包登记的字节与钉定一致，profile 钉的就是它
    except RuntimeError as exc:
        _fail("PROFILE_CONTENT_CONFLICT", str(exc))
    core = profile.validate_profile_core(world_v03_profile.content())
    present = _claim_profile(conn, scope_id, core)
    support_03 = protocol.RegistryContent.model_validate(upgrade.support_content())
    activation = upgrade.activation_policy()
    _check_action_roles(conn, activation["action_roles"])
    epoch = None if args.dry_run else _advance_epoch(conn, scope_id)
    surveyed = upgrade.survey(conn, scope_id)
    objects = surveyed["objects"]
    activated = [str(row["domain_id"]) for row in conn.execute(
        "SELECT DISTINCT domain_id FROM gov_activation_policies WHERE scope_id=%s ORDER BY domain_id",
        (scope_id,)).fetchall()]
    report = {"scope_id": scope_id, "from": v02, "to": v03, **upgrade.summary(objects),
              "not_rebound": surveyed["not_rebound"],
              "profile": {"profile_id": core.profile_id, "revision": core.revision,
                          "canonical_hash": core.canonical_hash, "already_installed": present},
              "creation_policies": [{"domain_id": jsonable(row["domain_id"]), "policy_seq": None}
                                    for row in policies],
              "activation_policies": [{"domain_id": domain_id, "policy_seq": None} for domain_id in activated],
              "registries": {v03: None, v02: None}, "auth_epoch": epoch}
    if args.dry_run:
        return {**report, "dry_run": True, "control_event_id": None, "mapping": upgrade.mapping(objects)}
    if not present:
        _insert_profile(conn, scope_id, core, args.actor, upgrade.REASON)
    report["registries"][v03] = _append_registry(conn, scope_id, "world", v03, support_03, args.actor)
    for item, row in zip(report["creation_policies"], policies):
        content = protocol.PolicyContent.model_validate(upgrade.creation_policy(row["content"]))
        item["policy_seq"] = _append_policy(conn, scope_id, item["domain_id"], content, args.actor, upgrade.REASON)
    for item in report["activation_policies"]:
        item["policy_seq"] = _append_activation_policy(conn, scope_id, item["domain_id"], activation)[1]
    fields = {"protocol_id": "world", "contract_version": v03, "profile_id": core.profile_id,
              "profile_revision": core.revision, "profile_canonical_hash": core.canonical_hash}
    for item in objects:
        protocol.insert_binding(conn, scope_id, item["object_id"], {**fields, "record_origin": item["record_origin"]},
                                registered_by=args.actor, detail={"registration": "upgrade_world", "from": v02},
                                binding_version=item["binding_version"] + 1)
    frozen = protocol.RegistryContent.model_validate({**support_02["content"], "can_write": False})
    report["registries"][v02] = _append_registry(conn, scope_id, "world", v02, frozen, args.actor)
    event_id = _audit(conn, scope_id, "upgrade_world", {**report, "contract_version": v03, "reason": upgrade.REASON},
                      args.actor)
    return {**report, "dry_run": False, "control_event_id": event_id}


def _invalid(exc: Any) -> str:
    """Pydantic 校验错误的简短说明：位置与原因，不回显输入。"""
    return "; ".join(f"{'.'.join(str(part) for part in error['loc']) or 'body'}: {error['msg']}"
                     for error in exc.errors()[:5])


def install_structure_policy(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """给本 scope 装一版结构策略（ADR-0022 决定二）：谁凭哪个位置可以做哪几种结构步骤。

    第一次装就是把这个 scope 交给结构核心：之后它的主体、角色指派与域只经结构接口或 structure-apply 写，三个旧脚本
    （add_principals.py、change_roles.py、add_domains.py）在它上面被库拒绝（迁移 0063 的栅栏）。只追加，policy_seq 为上一版
    加一；推进 auth_epoch，与在途的已授权事务串行。每条授权的持有位置必须是本 scope 的域。输出另列每条授权此刻有哪些人
    坐着；没人坐也照装（初始名册先装策略，再用 structure-apply 把管家加进来）。
    """
    from types import SimpleNamespace

    from pydantic import ValidationError

    from . import world_roster
    from .world_structure_models import PolicyContent

    try:
        content = PolicyContent.model_validate(_load_strict_json(args.content_json))
    except ValidationError as exc:
        _fail("INVALID_REQUEST", f"structure policy: {_invalid(exc)}")
    if not args.reason.strip():
        _fail("INVALID_REQUEST", "--reason must not be blank.")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    present = {str(row["domain_id"]) for row in conn.execute("SELECT domain_id FROM gov_domains WHERE scope_id=%s",
                                                             (scope_id,)).fetchall()}
    missing = sorted({grant.holder.domain_id for grant in content.grants} - present)
    if missing:
        _fail("DOMAIN_NOT_FOUND", f"These holder domains are not in this scope: {', '.join(missing)}.")
    epoch = _advance_epoch(conn, scope_id)
    seq = conn.execute("SELECT coalesce(max(policy_seq), 0) + 1 AS seq FROM gov_structure_policies WHERE scope_id=%s",
                       (scope_id,)).fetchone()["seq"]
    stored = content.model_dump(mode="json")
    conn.execute("INSERT INTO gov_structure_policies (scope_id, policy_seq, content, recorded_by, reason)"
                 " VALUES (%s,%s,%s,%s,%s)", (scope_id, seq, Jsonb(stored), args.actor, args.reason))
    digest = canon.digest(stored)
    _audit(conn, scope_id, "install_structure_policy",
           {"policy_seq": seq, "content_sha256": digest, "auth_epoch": epoch, "reason": args.reason}, args.actor)
    scope = conn.execute("SELECT scope_id::text, tenant_id, company_id FROM gov_scopes WHERE scope_id=%s",
                         (scope_id,)).fetchone()
    roster = world_roster.load(conn, SimpleNamespace(**scope))

    def seated(grant) -> list[dict[str, str]]:
        people = {item.principal_id for item in roster.assignments
                  if (item.domain_id, item.role) == (grant.holder.domain_id, grant.holder.role)
                  and roster.status(item) == "in_force"}
        return sorted(({"principal_id": person.principal_id, "display_name": person.display_name}
                       for person in roster.principals
                       if person.principal_id in people and person.principal_type == "human"),
                      key=lambda item: (item["display_name"], item["principal_id"]))

    return {"installed": True, "scope_id": scope_id, "policy_seq": seq, "first": seq == 1, "content_sha256": digest,
            "auth_epoch": epoch, "grants": [{**grant.model_dump(mode="json"), "seated": seated(grant)}
                                            for grant in content.grants]}


def structure_apply(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """经控制面办一次结构变更（ADR-0022 决定七）：与结构接口同一套检查、同一个写库函数、同一种变更记录，入口记
    control_plane，提交人是 --actor。只在已装结构策略的 scope 上办；没装的答 STRUCTURE_NOT_MANAGED。

    --change-json 加 --reason：在这个事务里现场准备并提交；加 --dry-run 只准备，输出请求与这一片改之前、改之后的名册，
    不写库。--request-json：原样提交一份 --dry-run 得到的请求，同一份再提交是重放、返回原结果。要能安全重试，先
    --dry-run 拿到请求，再用 --request-json 提交。写了库记一条 structure_apply 控制事件；重放与 --dry-run 不记。
    """
    from pydantic import TypeAdapter, ValidationError

    from . import world_structure
    from .errors import GovernedError
    from .world_structure_models import Intent, StructureRequest

    if args.request_json is not None and (args.reason is not None or args.dry_run):
        _fail("INVALID_REQUEST", "--request-json submits a prepared request as is: no --reason, no --dry-run.")
    if args.change_json is not None and args.reason is None:
        _fail("INVALID_REQUEST", "--change-json needs --reason.")
    try:
        change = None if args.change_json is None else TypeAdapter(Intent).validate_python(
            _load_strict_json(args.change_json))
        request = None if args.request_json is None else StructureRequest.model_validate(
            _load_strict_json(args.request_json))
    except ValidationError as exc:
        _fail("INVALID_REQUEST", _invalid(exc))
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    try:
        result = world_structure.apply_as_control_plane(conn, scope_id, label=args.actor, change=change,
                                                        reason=args.reason, request=request, dry_run=args.dry_run)
    except GovernedError as exc:
        _fail(exc.code, exc.message)
    except ValidationError as exc:
        _fail("INVALID_REQUEST", _invalid(exc))
    if not result["dry_run"] and not result["replayed"]:
        change = result["change"]
        _audit(conn, scope_id, "structure_apply", {
            "change_id": change["change_id"], "request_digest": change["request_digest"],
            "steps": [step["step"] for step in change["steps"]], "auth_epoch": change["auth_epoch"],
            "reason": change["reason"]}, args.actor)
    return result


# ------------------------------------------------------------ read isolation (ADR-0029)
# 读策略与读授权只经这几条命令写，命令只碰迁移 0069 的三张控制面表与控制事件；读面怎么用它们见 world_read_policy。


def _read_terms(args: argparse.Namespace) -> None:
    """三张表的 CHECK：操作人 1–200 字，理由去首尾空白 5–2000 字。先在这里拒，答 INVALID_REQUEST。"""
    if not 1 <= len(args.actor.strip()) <= 200:
        _fail("INVALID_REQUEST", "--actor must be 1-200 characters besides surrounding whitespace.")
    if not 5 <= len(args.reason.strip()) <= 2000:
        _fail("INVALID_REQUEST", "--reason must be 5-2000 characters besides surrounding whitespace.")


def _uuid_arg(value: str, flag: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        _fail("INVALID_REQUEST", f"{flag} must be a UUID.")


def install_read_policy(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """给本 scope 装一版读策略（ADR-0029）：第一次装就是这个 scope 开了读隔离，mode 定 shadow（只算不拦）还是 enforce。

    只追加，policy_seq 为上一版加一；先推进 auth_epoch，与在途的已授权事务串行，之后才核前提。只接受已是 world/0.3 的
    scope：有 0.3 的支持登记，绑在 world 上的对象当前都绑在 0.3，否则 PROTOCOL_NOT_SUPPORTED（先 upgrade-world）。
    enforce 另要本进程的每个读面都已接上读策略（world_read_policy.UNWIRED 为空），否则 READ_SURFACES_UNWIRED：还有读面
    按 scope 全读时开 enforce，那些读面照样越界。回退不换镜像、不迁移：再装一版 mode 为 shadow 的。
    """
    from pydantic import ValidationError

    from .world_read_policy import UNWIRED, ReadPolicy

    try:
        content = ReadPolicy.model_validate(_load_strict_json(args.content_json))
    except ValidationError as exc:
        _fail("INVALID_REQUEST", f"read policy: {_invalid(exc)}")
    if content.mode == "enforce" and UNWIRED:
        _fail("READ_SURFACES_UNWIRED", "enforce needs every read surface wired through the read policy; still unwired: "
              + ", ".join(f"{method} {path}" for method, path in sorted(UNWIRED)))
    _read_terms(args)
    scope_id, v03 = args.scope_id, "world/0.3"
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    epoch = _advance_epoch(conn, scope_id)
    if protocol.current_registry(conn, scope_id, "world", v03) is None:
        _fail("PROTOCOL_NOT_SUPPORTED", f"Read isolation needs a {v03} scope; this scope has no {v03} support registry.")
    stale = conn.execute(
        """SELECT contract_version, count(*) AS objects FROM (
               SELECT DISTINCT ON (object_id) protocol_id, contract_version FROM gov_object_protocol_bindings
                WHERE scope_id=%s ORDER BY object_id, binding_version DESC, recorded_at DESC, binding_id DESC) b
            WHERE protocol_id='world' AND contract_version <> %s
            GROUP BY contract_version ORDER BY contract_version""", (scope_id, v03)).fetchall()
    if stale:
        found = ", ".join(f"{row['objects']} at {row['contract_version']}" for row in stale)
        _fail("PROTOCOL_NOT_SUPPORTED", f"Every world object must be bound to {v03} first (upgrade-world); found {found}.")
    seq = conn.execute("SELECT coalesce(max(policy_seq), 0) + 1 AS seq FROM gov_read_policies WHERE scope_id=%s",
                       (scope_id,)).fetchone()["seq"]
    stored = content.model_dump(mode="json")
    conn.execute("INSERT INTO gov_read_policies (scope_id, policy_seq, content, recorded_by, reason)"
                 " VALUES (%s,%s,%s,%s,%s)", (scope_id, seq, Jsonb(stored), args.actor, args.reason))
    digest = canon.digest(stored)
    event = _audit(conn, scope_id, "install_read_policy", {
        "policy_seq": seq, "mode": content.mode, "content_sha256": digest, "auth_epoch": epoch, "reason": args.reason},
        args.actor)
    return {"installed": True, "scope_id": scope_id, "policy_seq": seq, "first": seq == 1, "content": stored,
            "content_sha256": digest, "auth_epoch": epoch, "control_event_id": event}


def grant_read(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """给一个主体发一条读授权（R5）：范围是整个 scope、一个域或一个对象，级别 stub、formal 或 full，到期时刻必填。

    --read-as（代读，R6）只给 scope 级授权、只给 Agent。只放宽，不推进 auth_epoch。授权到期或被 revoke-read 撤销后失效；
    没装读策略的 scope 也能发，在那里它不起作用。
    """
    _read_terms(args)
    principal_id = _uuid_arg(args.principal_id, "--principal-id")
    domain_id = None if args.domain_id is None else _uuid_arg(args.domain_id, "--domain-id")
    object_id = None if args.object_id is None else _uuid_arg(args.object_id, "--object-id")
    target_kind = "scope" if args.scope_wide else "domain" if domain_id else "object"
    if args.read_as and target_kind != "scope":
        _fail("INVALID_REQUEST", "--read-as is only for a scope-wide grant.")
    try:
        valid_until = datetime.fromisoformat(args.valid_until)
    except ValueError:
        valid_until = None
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    if valid_until is None or valid_until.utcoffset() is None or not conn.execute(
            "SELECT %s::timestamptz > clock_timestamp() AS future", (valid_until,)).fetchone()["future"]:
        _fail("INVALID_REQUEST", "--valid-until must be a future ISO 8601 time with a time zone.")
    principal = conn.execute("SELECT principal_type, active FROM gov_principals WHERE scope_id=%s AND principal_id=%s",
                             (scope_id, principal_id)).fetchone()
    if principal is None or not principal["active"]:
        _fail("PRINCIPAL_NOT_FOUND", "No active principal with this id exists in the scope.")
    if args.read_as and principal["principal_type"] != "agent":
        _fail("INVALID_REQUEST", "--read-as is for a service agent reading on behalf of a person.")
    if domain_id and conn.execute("SELECT 1 FROM gov_domains WHERE scope_id=%s AND domain_id=%s",
                                  (scope_id, domain_id)).fetchone() is None:
        _fail("DOMAIN_NOT_FOUND", "No domain with this id exists in the scope.")
    if object_id and conn.execute("SELECT 1 FROM gov_objects WHERE scope_id=%s AND object_id=%s",
                                  (scope_id, object_id)).fetchone() is None:
        _fail("OBJECT_NOT_FOUND", "No object with this id exists in the scope.")
    row = conn.execute(
        """INSERT INTO gov_read_grants (scope_id, grantee_id, target_kind, domain_id, object_id, level, read_as,
                                        valid_until, actor_label, reason)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING grant_id, grantee_id, target_kind, domain_id, object_id, level, read_as, valid_from, valid_until""",
        (scope_id, principal_id, target_kind, domain_id, object_id, args.level, args.read_as, valid_until, args.actor,
         args.reason)).fetchone()
    grant = jsonable(dict(row))
    event = _audit(conn, scope_id, "read_grant_issued", {**grant, "reason": args.reason}, args.actor)
    return {"scope_id": scope_id, **grant, "control_event_id": event}


def revoke_read(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """撤销一条还在生效的读授权。先推进 auth_epoch：已过栅栏的在途读按旧授权读完，之后开始的读就没有它了。
    已撤销、已到期或不在本 scope 的是 GRANT_NOT_FOUND。"""
    _read_terms(args)
    grant_id = _uuid_arg(args.grant_id, "--grant-id")
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    epoch = _advance_epoch(conn, scope_id)
    grant = conn.execute(
        """SELECT grant_id, grantee_id FROM gov_read_grants g
            WHERE scope_id=%s AND grant_id=%s AND valid_until > clock_timestamp()
              AND NOT EXISTS (SELECT 1 FROM gov_read_grant_revocations r
                               WHERE r.scope_id=g.scope_id AND r.grant_id=g.grant_id)""",
        (scope_id, grant_id)).fetchone()
    if grant is None:
        _fail("GRANT_NOT_FOUND", "No grant in force with this id exists in the scope.")
    revoked_at = conn.execute(
        "INSERT INTO gov_read_grant_revocations (scope_id, grant_id, actor_label, reason) VALUES (%s,%s,%s,%s)"
        " RETURNING recorded_at", (scope_id, grant_id, args.actor, args.reason)).fetchone()["recorded_at"]
    detail = jsonable({"grant_id": grant["grant_id"], "grantee_id": grant["grantee_id"], "auth_epoch": epoch})
    event = _audit(conn, scope_id, "read_grant_revoked", {**detail, "reason": args.reason}, args.actor)
    return {"scope_id": scope_id, **detail, "revoked_at": jsonable(revoked_at), "control_event_id": event}


def list_read_grants(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """列出本 scope 的读授权，生效、到期、撤销的都在，每条带 status（in_force、expired、revoked）；可按 --principal-id 筛。
    不能按「多少天没用过」筛：凭授权与代读的读记在运行日志（governed_read，ADR-0029），不进库，控制面读不到；要筛得另立
    使用记录（同凭证的 last_used_at 要一列与迁移），等有真实需求再做。"""
    principal_id = None if args.principal_id is None else _uuid_arg(args.principal_id, "--principal-id")
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id)
    rows = conn.execute(
        """SELECT g.grant_id, g.grantee_id, g.target_kind, g.domain_id, g.object_id, g.level, g.read_as,
                  g.valid_from, g.valid_until, g.actor_label, g.reason, g.recorded_at,
                  CASE WHEN r.grant_id IS NOT NULL THEN 'revoked'
                       WHEN g.valid_until <= clock_timestamp() THEN 'expired' ELSE 'in_force' END AS status,
                  r.recorded_at AS revoked_at, r.actor_label AS revoked_by, r.reason AS revoke_reason
             FROM gov_read_grants g
             LEFT JOIN gov_read_grant_revocations r ON r.scope_id=g.scope_id AND r.grant_id=g.grant_id
            WHERE g.scope_id=%s AND (%s::uuid IS NULL OR g.grantee_id=%s::uuid)
            ORDER BY g.recorded_at, g.grant_id""", (args.scope_id, principal_id, principal_id)).fetchall()
    return {"scope_id": args.scope_id, "grants": jsonable([dict(row) for row in rows])}


def read_policy_report(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """只读预演（ADR-0029）：按本 scope 当前的读策略，每个主体在各域的级别，以及 enforce 时会失去读权限的主体。

    只列今天能读的主体：在职、scope 内有生效指派（没有的今天就是 403，开不开都一样）。他们今天读 scope 内的全部
    （0.3 契约第 15.1 节），所以「会失去」就是有域低于 full，列出这些域与那时的级别。级别与读面同用 world_read_policy 的
    load、domain_access，只含静态规则 R1、R2、R5；R3、R4 要看事件，不在预演里，所以给的是下限。对象级授权另列。
    没装读策略的 scope 是 READ_POLICY_NOT_INSTALLED：先装一版 shadow 再看。
    """
    from types import SimpleNamespace

    from . import world_read_policy as policy
    from .errors import GovernedError

    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    installed = conn.execute("SELECT policy_seq, content FROM gov_read_policies WHERE scope_id=%s"
                             " ORDER BY policy_seq DESC LIMIT 1", (scope_id,)).fetchone()
    if installed is None:
        _fail("READ_POLICY_NOT_INSTALLED", "The scope has no read policy; install one with mode shadow first.")
    domains = conn.execute("SELECT domain_id::text AS domain_id, name FROM gov_domains WHERE scope_id=%s"
                           " ORDER BY name, domain_id", (scope_id,)).fetchall()
    people = conn.execute("SELECT principal_id::text AS principal_id, principal_type, display_name FROM gov_principals"
                          " WHERE scope_id=%s AND active ORDER BY display_name, principal_id", (scope_id,)).fetchall()
    principals, would_lose = [], []
    for person in people:
        try:
            scope = policy.load(conn, SimpleNamespace(scope_id=scope_id, principal_id=person["principal_id"]))
        except GovernedError as exc:
            if exc.code != "FORBIDDEN":
                raise
            continue
        levels = {domain["domain_id"]: policy.domain_access(scope, domain["domain_id"]) for domain in domains}
        principals.append({**person, "levels": {key: value.name.lower() for key, value in levels.items()},
                           "object_grants": {key: value.name.lower() for key, value in scope.object_levels.items()}})
        lost = [{**domain, "level": levels[domain["domain_id"]].name.lower()} for domain in domains
                if levels[domain["domain_id"]] < policy.Access.FULL]
        if lost:
            would_lose.append({**person, "domains": lost})
    return {"scope_id": scope_id, "policy_seq": installed["policy_seq"], "policy": installed["content"],
            "domains": domains, "principals": principals, "would_lose": would_lose}


def status(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    profiles = conn.execute(
        """SELECT profile_id, revision, canonical_hash, record_origin, experimental, recorded_at
           FROM gov_method_profile_revisions WHERE scope_id=%s
           ORDER BY profile_id, revision""", (scope_id,),
    ).fetchall()
    policies = conn.execute(
        """SELECT domain_id, policy_seq, content->>'default_protocol' AS default_protocol,
                  content->>'default_contract_version' AS default_contract_version, recorded_at
           FROM gov_protocol_policies WHERE scope_id=%s
           ORDER BY domain_id NULLS FIRST, policy_seq""", (scope_id,),
    ).fetchall()
    registries = conn.execute(
        """SELECT protocol_id, contract_version, registry_seq, content, recorded_at
           FROM gov_protocol_support_registry WHERE scope_id=%s
           ORDER BY protocol_id, registry_seq""", (scope_id,),
    ).fetchall()
    # 各契约版本当前生效的写开关：按版本登记的协议每版取最新一行，其余协议整体取最新一行（同 protocol.current_registry）。
    write_switches = conn.execute(
        """SELECT DISTINCT ON (protocol_id, CASE WHEN protocol_id IN ('world.method','world')
                                                 THEN contract_version END)
                  protocol_id, contract_version, registry_seq,
                  (content->>'can_create')::boolean AS can_create,
                  (content->>'can_write')::boolean AS can_write,
                  (content->>'evidence_upload')::boolean AS evidence_upload
           FROM gov_protocol_support_registry WHERE scope_id=%s
           ORDER BY protocol_id, CASE WHEN protocol_id IN ('world.method','world') THEN contract_version END,
                    registry_seq DESC""", (scope_id,),
    ).fetchall()
    bindings = conn.execute(
        """SELECT protocol_id, contract_version, count(*) AS objects
           FROM gov_object_protocol_bindings WHERE scope_id=%s
           GROUP BY protocol_id, contract_version ORDER BY protocol_id""", (scope_id,),
    ).fetchall()
    unbound = conn.execute(
        """SELECT count(*) AS n FROM gov_objects o WHERE o.scope_id=%s AND NOT EXISTS (
               SELECT 1 FROM gov_object_protocol_bindings b
               WHERE b.scope_id=o.scope_id AND b.object_id=o.object_id)""", (scope_id,),
    ).fetchone()
    events = conn.execute(
        """SELECT event_type, detail->>'contract_version' AS contract_version, actor, recorded_at
           FROM gov_protocol_control_events
           WHERE scope_id=%s ORDER BY recorded_at DESC, event_id DESC LIMIT 20""", (scope_id,),
    ).fetchall()
    # 取上下文的留痕：报出行数与占用，供运维按量监控；到期整包清理见 purge-context-packs（ADR-0030）。
    packs = conn.execute(
        """SELECT count(*) AS rows, COALESCE(sum(pg_column_size(p.*)), 0) AS bytes,
                  min(created_at) AS oldest, max(created_at) AS newest
           FROM gov_world_context_packs p WHERE scope_id=%s""", (scope_id,),
    ).fetchone()
    return jsonable({
        "scope_id": scope_id, "profiles": profiles, "policies": policies,
        "registries": registries, "write_switches": write_switches, "bindings": bindings,
        "unbound_object_count": unbound["n"], "recent_control_events": events,
        "context_packs": dict(packs),
    })


# ------------------------------------------------------------ 上下文包的保留期（ADR-0030）
# 整包到期整行删除，索引行和它的引用清单留下（迁移 0070）。补齐与清理在同一 scope 上互斥（事务级 advisory 锁），不拿 scope
# 栅栏：两者只碰已经提交的包，拿栅栏会让这段时间里这家公司的治理动作全部排队。

RETENTION_DAYS = 90
RETENTION_MIN_DAYS = 30  # 规则分的 later_read 读 30 天内的包（scripts/rule_scores/，ADR-0030 决定 1）
RETENTION_DAYS_TEXT = re.compile(r"([1-9][0-9]{0,4})d")
_PACK_BATCH = 200


def _retention_lock(conn: psycopg.Connection, scope_id: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (f"context-pack-retention:{scope_id}",))


def _pack_batches(conn: psycopg.Connection, scope_id: str, ids: list[Any]) -> Iterator[list[dict[str, Any]]]:
    """按批取整包：每批 _PACK_BATCH 个 id 的整行。"""
    for offset in range(0, len(ids), _PACK_BATCH):
        yield conn.execute(
            "SELECT * FROM gov_world_context_packs WHERE scope_id=%s AND context_pack_id = ANY(%s::uuid[])",
            (scope_id, ids[offset:offset + _PACK_BATCH])).fetchall()


def backfill_context_pack_index(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """给还没有索引行的上下文包补上索引行：迁移 0070 之前落的包，以及 0.1、0.2 的取上下文落的包（冻结的模块
    不写索引）。只补缺的，已有的不动，重跑收敛；算法与取上下文时写的同一份（world_context_pack_index）。"""
    _read_terms(args)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id)
    _retention_lock(conn, args.scope_id)
    ids = [row["context_pack_id"] for row in conn.execute(
        """SELECT p.context_pack_id FROM gov_world_context_packs p
            WHERE p.scope_id=%s AND NOT EXISTS (SELECT 1 FROM gov_world_context_pack_index i
                                                 WHERE i.scope_id=p.scope_id AND i.context_pack_id=p.context_pack_id)
            ORDER BY p.created_at, p.context_pack_id""", (args.scope_id,)).fetchall()]
    for rows in _pack_batches(conn, args.scope_id, ids):
        for row in rows:
            world_context_pack_index.write(
                conn, scope_id=row["scope_id"], context_pack_id=row["context_pack_id"],
                principal_id=row["principal_id"], object_id=row["object_id"], created_at=row["created_at"],
                pack=row["pack"], plan=row["plan"], coverage=row["coverage"], budget=row["budget"])
    if ids:
        _audit(conn, args.scope_id, "context_pack_index_backfilled", {"indexed": len(ids), "reason": args.reason},
               args.actor)
    total = conn.execute("SELECT count(*) AS n FROM gov_world_context_pack_index WHERE scope_id=%s",
                         (args.scope_id,)).fetchone()["n"]
    return {"scope_id": args.scope_id, "indexed": len(ids), "index_rows": total}


def purge_context_packs(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """删掉早于 --older-than 的整个上下文包，索引行留下（ADR-0030）。默认只出计划，在只读事务里：要删的包数、
    占用与最早最晚的时刻，早于阈值却还没有索引行的包数，以及摘要与索引行对不上的包。加 --apply 才删：还有没索引的过期包
    就拒绝（先跑 backfill-context-pack-index）；先记一行清理（包表的闸门只认本事务记的这一行），再删摘要对得上的包。
    对不上的包不删，id 与条数列在输出里，状态是 partial，命令以 3 退出（main），好让人看到。"""
    given = RETENTION_DAYS_TEXT.fullmatch(args.older_than)
    if given is None:
        _fail("INVALID_REQUEST", "--older-than must be a whole number of days, such as 90d.")
    days = int(given.group(1))
    if days < RETENTION_MIN_DAYS:
        _fail("RETENTION_BELOW_MINIMUM", f"--older-than must be at least {RETENTION_MIN_DAYS}d: rule scoring's "
                                         f"later_read reads the last {RETENTION_MIN_DAYS} days of context packs.")
    _read_terms(args)
    if not args.apply:
        conn.execute("SET TRANSACTION READ ONLY")
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id)
    _retention_lock(conn, args.scope_id)
    older_than = conn.execute("SELECT clock_timestamp() - make_interval(days => %s) AS t", (days,)).fetchone()["t"]
    expired = conn.execute(
        """SELECT p.context_pack_id, p.created_at, pg_column_size(p.*) AS bytes, i.content_digest
             FROM gov_world_context_packs p
             LEFT JOIN gov_world_context_pack_index i
                    ON i.scope_id=p.scope_id AND i.context_pack_id=p.context_pack_id
            WHERE p.scope_id=%s AND p.created_at < %s
            ORDER BY p.created_at, p.context_pack_id""", (args.scope_id, older_than)).fetchall()
    indexed = {row["context_pack_id"]: row for row in expired if row["content_digest"] is not None}
    # 摘要对不上的包不删也不放弃：索引行不可改，包又只能经清理删，放弃整个事务会让以后每次 --apply 都卡在它上面。
    mismatched = {row["context_pack_id"] for rows in _pack_batches(conn, args.scope_id, list(indexed)) for row in rows
                  if world_context_pack_index.content_digest(row["pack"], row["plan"], row["coverage"], row["budget"])
                  != indexed[row["context_pack_id"]]["content_digest"]}
    doomed = [row for pack_id, row in indexed.items() if pack_id not in mismatched]
    plan = {"scope_id": args.scope_id, "days": days, "older_than": older_than,
            "packs": {"rows": len(doomed), "bytes": sum(row["bytes"] for row in doomed),
                      "oldest": min((row["created_at"] for row in doomed), default=None),
                      "newest": max((row["created_at"] for row in doomed), default=None)},
            "unindexed": len(expired) - len(indexed),
            "digest_mismatch": {"count": len(mismatched), "context_pack_ids": sorted(map(str, mismatched))}}
    if not args.apply:
        return {**plan, "status": "plan"}
    if plan["unindexed"]:
        _fail("INVALID_STATE", f"{plan['unindexed']} expired context packs have no index row yet; "
                               "run backfill-context-pack-index first.")
    if not doomed:
        return {**plan, "status": "partial" if mismatched else "nothing_to_purge"}
    purge_id = str(conn.execute(
        """INSERT INTO gov_world_context_pack_purges (scope_id, older_than, row_count, actor_label, reason)
           VALUES (%s,%s,%s,%s,%s) RETURNING purge_id""",
        (args.scope_id, older_than, len(doomed), args.actor, args.reason)).fetchone()["purge_id"])
    ids = [row["context_pack_id"] for row in doomed]
    deleted = sum(conn.execute(
        "DELETE FROM gov_world_context_packs WHERE scope_id=%s AND context_pack_id = ANY(%s::uuid[])",
        (args.scope_id, ids[offset:offset + _PACK_BATCH])).rowcount for offset in range(0, len(ids), _PACK_BATCH))
    if deleted != len(doomed):
        _fail("INVALID_STATE", f"Deleted {deleted} context packs, planned {len(doomed)}; nothing was deleted.")
    _audit(conn, args.scope_id, "context_packs_purged", jsonable({
        "purge_id": purge_id, "days": days, "older_than": older_than, "rows": deleted,
        "bytes": plan["packs"]["bytes"], "digest_mismatch": plan["digest_mismatch"], "reason": args.reason}),
        args.actor)
    return {**plan, "status": "partial" if mismatched else "purged", "purge_id": purge_id}


# ------------------------------------------------------------ credentials
# 凭证只以摘要入库；新凭证只写进 0600 的私有文件（不覆盖已有文件），命令输出与审计事件里都没有它。
# 文件先占位、事务提交之后才写入：提交失败就删掉占位，不留无效的凭证文件，同一路径也能重试。


@contextmanager
def _token_file(path: str) -> Iterator[Callable[[str], None]]:
    """占住一个新路径并交出写入函数；块内出错（含提交失败）就删掉占位文件。"""
    if not path:
        _fail("INVALID_REQUEST", "token_file is required.")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        _fail("TOKEN_FILE_EXISTS", "The token file must be a new path; existing files are never overwritten.")
    except OSError as exc:
        _fail("TOKEN_FILE_UNWRITABLE", f"The token file cannot be created ({exc.__class__.__name__}).")
    stream = os.fdopen(fd, "w", encoding="utf-8")

    def write(token: str) -> None:
        stream.write(token + "\n")
        stream.close()

    try:
        yield write
    except BaseException:
        stream.close()
        os.unlink(path)
        raise
    stream.close()


def _commit_then_write(conn: psycopg.Connection, write: Callable[[str], None], token: str,
                       credential_id: str, *, kind: str = "Credential") -> None:
    conn.commit()
    try:
        write(token)
    except OSError as exc:
        recovery = "issue a new invitation to invalidate this one" if kind == "Invitation" else "revoke it and issue a new one"
        _fail("TOKEN_FILE_UNWRITABLE", f"{kind} {credential_id} was committed but its token could not be written"
              f" ({exc.__class__.__name__}); {recovery}.")


def _advance_epoch(conn: psycopg.Connection, scope_id: str) -> int:
    """推进 scope 的 auth_epoch：锁住 scope 行，等在途的已授权事务提交后才继续，与撤角色、换激活策略一样。"""
    return conn.execute("UPDATE gov_scopes SET auth_epoch=auth_epoch+1 WHERE scope_id=%s RETURNING auth_epoch",
                        (scope_id,)).fetchone()["auth_epoch"]


def _revoke_service_selection(conn, scope_id, principal_id, selection_id):
    selected = conn.execute("""SELECT * FROM gov_world_app_source_selections
        WHERE scope_id=%s AND principal_id=%s AND selection_id=%s ORDER BY version DESC LIMIT 1""",
        (scope_id, principal_id, selection_id)).fetchone()
    if selected["status"] != "revoked":
        conn.execute("""INSERT INTO gov_world_app_source_selections
            (scope_id,principal_id,selection_id,version,idempotency_key,status,payload,created_at)
            VALUES (%s,%s,%s,%s,%s,'revoked',%s,%s)""", (scope_id, principal_id,
            selected["selection_id"], selected["version"] + 1, selected["idempotency_key"], Jsonb(selected["payload"]), selected["created_at"]))


def configure_source_service(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Create an agent-owned source selection and an exact, expiring service binding."""
    from .world_app_sources_models import SourceChoice

    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    principal = conn.execute("SELECT principal_type,active FROM gov_principals WHERE scope_id=%s AND principal_id=%s",
                             (args.scope_id, args.principal_id)).fetchone()
    if principal is None or not principal["active"] or principal["principal_type"] != "agent":
        _fail("INVALID_REQUEST", "A source service requires an active agent in this company.")
    current = conn.execute("SELECT * FROM gov_world_source_services WHERE scope_id=%s AND principal_id=%s ORDER BY version DESC LIMIT 1",
                           (args.scope_id, args.principal_id)).fetchone()
    version = current["version"] if current else 0
    if args.expected_version != version:
        _fail("VERSION_CONFLICT", "Read the current service binding before changing it.")
    try:
        choice = SourceChoice.model_validate(_load_strict_json(args.choice_json))
        valid_until = datetime.fromisoformat(args.valid_until)
    except ValueError:
        _fail("INVALID_REQUEST", "Provide a valid source choice and an explicit future, timezone-aware expiry.")
    if (valid_until.utcoffset() is None or not conn.execute("SELECT %s::timestamptz>clock_timestamp() AS valid", (valid_until,)).fetchone()["valid"]
            or choice.source.adapter != "work-increment/0.1" or choice.read_evidence is None or choice.transfer_evidence is None
            or choice.version_scope == "authorized_increments" and choice.history is None
            or not choice.target_task_ids and not choice.target_mission_ids and not choice.target_domain_ids):
        _fail("INVALID_REQUEST", "Declare a bounded work-increment source, read/transfer evidence, actual history and targets, and a future expiry.")
    for person_id in {args.reviewer_id, args.maintainer_id}:
        person = conn.execute("""SELECT p.principal_id FROM gov_principals p
            WHERE p.scope_id=%s AND p.principal_id=%s AND p.active AND p.principal_type='human'
              AND EXISTS (SELECT 1 FROM gov_role_assignments a WHERE a.scope_id=p.scope_id AND a.principal_id=p.principal_id
                  AND a.active AND a.valid_from<=clock_timestamp() AND (a.valid_to IS NULL OR a.valid_to>clock_timestamp()))""",
            (args.scope_id, person_id)).fetchone()
        if person is None:
            _fail("INVALID_REQUEST", "Name active in-company people for source review and service maintenance.")
    for kind, ids in (("Task", choice.target_task_ids), ("Mission", choice.target_mission_ids)):
        for object_id in ids:
            target = conn.execute("SELECT object_type FROM gov_objects WHERE scope_id=%s AND object_id=%s", (args.scope_id, object_id)).fetchone()
            binding = protocol.current_binding(conn, args.scope_id, str(object_id)) if target else None
            if (target is None or target["object_type"] != kind or binding is None
                    or binding["protocol_id"] != "world" or binding["contract_version"] != "world/0.3"):
                _fail("INVALID_REQUEST", "Each target must be an existing world0.3 Task or Mission of this company.")
    for domain_id in choice.target_domain_ids:
        if conn.execute("SELECT 1 FROM gov_domains WHERE scope_id=%s AND domain_id=%s", (args.scope_id, domain_id)).fetchone() is None:
            _fail("INVALID_REQUEST", "Each target domain must be a domain of this company.")
    if not args.reason.strip():
        _fail("INVALID_REQUEST", "Retain the reason for this exact source service authorization.")
    previous_choice = conn.execute("""SELECT * FROM gov_world_app_source_selections
        WHERE scope_id=%s AND principal_id=%s AND selection_id=%s ORDER BY version DESC LIMIT 1""",
        (args.scope_id, args.principal_id, current["selection_id"])).fetchone() if current else None
    unchanged = previous_choice and previous_choice["status"] == "active" and previous_choice["payload"]["choice"] == choice.model_dump(mode="json")
    selection_id = str(previous_choice["selection_id"]) if unchanged else str(uuid4())
    selection_version = previous_choice["version"] if unchanged else 1
    payload = {"choice": choice.model_dump(mode="json"), "authorization_basis": "control_plane_approved_service",
               "reviewer_id": args.reviewer_id, "reason": args.reason}
    if not unchanged:
        if current:
            _revoke_service_selection(conn, args.scope_id, args.principal_id, current["selection_id"])
        conn.execute("""INSERT INTO gov_world_app_source_selections
            (scope_id,principal_id,selection_id,version,idempotency_key,status,payload)
            VALUES (%s,%s,%s,1,%s,'active',%s)""", (args.scope_id, args.principal_id, selection_id,
            f"source-service-choice:{selection_id}", Jsonb(payload)))
    row = conn.execute("""INSERT INTO gov_world_source_services
        (scope_id,principal_id,version,selection_id,selection_version,enabled,valid_until,reviewer_id,maintainer_id,reason)
        VALUES (%s,%s,%s,%s,%s,true,%s,%s,%s,%s) RETURNING *""", (args.scope_id, args.principal_id, version + 1,
        selection_id, selection_version, valid_until, args.reviewer_id, args.maintainer_id, args.reason)).fetchone()
    epoch = _advance_epoch(conn, args.scope_id)
    event = _audit(conn, args.scope_id, "source_service.configured", {**jsonable(row), "auth_epoch": epoch}, args.actor)
    return {**jsonable(row), "event_id": event, "auth_epoch": epoch}


def disable_source_service(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """Revoke new writes and unexecuted source requests; keep history and prior business decisions."""
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    current = conn.execute("SELECT * FROM gov_world_source_services WHERE scope_id=%s AND principal_id=%s ORDER BY version DESC LIMIT 1",
                           (args.scope_id, args.principal_id)).fetchone()
    if current is None or current["version"] != args.expected_version:
        _fail("VERSION_CONFLICT", "Read the current service binding before disabling it.")
    if not args.reason.strip():
        _fail("INVALID_REQUEST", "Retain the reason for disabling this service authorization.")
    _revoke_service_selection(conn, args.scope_id, args.principal_id, current["selection_id"])
    row = conn.execute("""INSERT INTO gov_world_source_services
        (scope_id,principal_id,version,selection_id,selection_version,enabled,valid_until,reviewer_id,maintainer_id,reason)
        VALUES (%s,%s,%s,%s,%s,false,%s,%s,%s,%s) RETURNING *""", (args.scope_id, args.principal_id, current["version"] + 1,
        current["selection_id"], current["selection_version"], current["valid_until"], current["reviewer_id"], current["maintainer_id"], args.reason)).fetchone()
    epoch = _advance_epoch(conn, args.scope_id)
    event = _audit(conn, args.scope_id, "source_service.disabled", {**jsonable(row), "auth_epoch": epoch}, args.actor)
    return {**jsonable(row), "event_id": event, "auth_epoch": epoch}


def _check_credential_terms(expires_in_days: int | None, issued_to: str | None, purpose: str | None) -> None:
    if expires_in_days is not None and expires_in_days < 1:
        _fail("INVALID_REQUEST", "expires_in_days must be at least 1.")
    for name, value, limit in (("issued_to", issued_to, 200), ("purpose", purpose, 500)):
        if value is not None and (not isinstance(value, str) or value != value.strip() or not 1 <= len(value) <= limit):
            _fail("INVALID_REQUEST", f"{name} must be trimmed text of 1 to {limit} characters.")


def _new_credential(conn: psycopg.Connection, scope_id: str, principal_id: str, label: str,
                    expires_in_days: int | None, access_level: str = "full",
                    issued_to: str | None = None, purpose: str | None = None) -> tuple[dict[str, Any], str]:
    """插入新凭证的摘要，返回凭证行与凭证本身；expires_in_days 为 None 表示显式声明永不过期。
    access_level 是 full 或 read（只读凭证，#161）。"""
    _check_credential_terms(expires_in_days, issued_to, purpose)
    principal = conn.execute("SELECT active FROM gov_principals WHERE scope_id=%s AND principal_id=%s",
                             (scope_id, principal_id)).fetchone()
    if principal is None or not principal["active"]:
        _fail("PRINCIPAL_NOT_FOUND", "The principal does not exist or is inactive in this scope.")
    token = secrets.token_urlsafe(48)
    row = conn.execute(
        """INSERT INTO gov_credentials (scope_id, principal_id, credential_digest, label, expires_at, access_level,
                                       issued_to, purpose)
           VALUES (%s, %s, %s, %s, CASE WHEN %s::int IS NULL THEN NULL
                                        ELSE clock_timestamp() + make_interval(days => %s::int) END, %s, %s, %s)
           RETURNING credential_id, principal_id, label, created_at, expires_at, access_level, issued_to, purpose""",
        (scope_id, principal_id, hashlib.sha256(token.encode("utf-8")).hexdigest(), label,
         expires_in_days, expires_in_days, access_level, issued_to, purpose),
    ).fetchone()
    return jsonable(dict(row)), token


def issue_credential(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """给本 scope 的一个在用主体签发 Bearer 凭证，有效期写明天数或显式声明永不过期；--read-only 签只读凭证。"""
    access_level = "read" if getattr(args, "read_only", False) else "full"
    with _token_file(args.token_file) as write:
        _begin(conn, args.scope_id)
        _require_scope(conn, args.scope_id, lock=True)
        issued, token = _new_credential(conn, args.scope_id, args.principal_id, args.label, args.expires_in_days,
                                        access_level, getattr(args, "issued_to", None), getattr(args, "purpose", None))
        _audit(conn, args.scope_id, "credential_issued", {
            "credential_id": issued["credential_id"], "principal_id": args.principal_id,
            "access_level": access_level, "expires_at": issued["expires_at"],
            "issued_to": issued["issued_to"], "purpose": issued["purpose"], "reason": args.reason}, args.actor)
        _commit_then_write(conn, write, token, issued["credential_id"])
    return {**issued, "token_file": args.token_file}


def _email(value: str | None) -> str | None:
    """登录邮箱：去空白、小写；只核形状（ADR-0017：邮箱只当登录名，world 不发信）。"""
    if value is None:
        return None
    email = value.strip().lower()
    if not 3 <= len(email) <= 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        _fail("INVALID_REQUEST", "email must look like name@domain (at most 254 characters).")
    return email


def issue_invite(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """24 小时一次性本人邀请码，只写进私有文件；重签使同人旧未领码失效，不动已有凭证。
    带 --email 的码是设密码用的（ADR-0017）：在登录页凭它给这个邮箱设密码、连上这个人，不在这里签凭证。"""
    issued_to, purpose = getattr(args, "issued_to", None), getattr(args, "purpose", None)
    email = _email(getattr(args, "email", None))
    _check_credential_terms(args.expires_in_days, issued_to, purpose)
    if args.grace_minutes < 0:
        _fail("INVALID_REQUEST", "grace_minutes cannot be negative.")
    with _token_file(args.invite_file) as write:
        _begin(conn, args.scope_id)
        _require_scope(conn, args.scope_id, lock=True)
        principal = conn.execute("SELECT principal_type,active FROM gov_principals WHERE scope_id=%s AND principal_id=%s",
                                 (args.scope_id, args.principal_id)).fetchone()
        if not principal or not principal["active"] or principal["principal_type"] != "human":
            _fail("PRINCIPAL_NOT_FOUND", "Invitations require an existing active human principal in this scope.")
        previous = conn.execute("UPDATE gov_credential_invites SET expires_at=clock_timestamp()"
            " WHERE scope_id=%s AND principal_id=%s AND claimed_at IS NULL AND expires_at>clock_timestamp()"
            " RETURNING invite_id", (args.scope_id, args.principal_id)).fetchall()
        code = secrets.token_urlsafe(32)
        row = conn.execute("""INSERT INTO gov_credential_invites
            (scope_id,principal_id,invite_digest,access_level,credential_expires_in_days,label,issued_to,purpose,grace_minutes,
             email)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING invite_id,principal_id,access_level,credential_expires_in_days,expires_at,label,issued_to,purpose,grace_minutes""",
            (args.scope_id, args.principal_id, hashlib.sha256(code.encode()).hexdigest(),
             "read" if getattr(args, "read_only", False) else "full", args.expires_in_days, args.label,
             issued_to, purpose, args.grace_minutes, email)).fetchone()
        issued = {**jsonable(dict(row)), "for_password_setup": email is not None}
        _audit(conn, args.scope_id, "credential_invite_issued", {**issued, "reason": args.reason,
            "superseded_invite_ids": [str(row["invite_id"]) for row in previous]}, args.actor)
        _commit_then_write(conn, write, code, issued["invite_id"], kind="Invitation")
    return {**issued, "invite_file": args.invite_file, **({"email": email} if email else {})}


def _linked_account(conn: psycopg.Connection, scope_id: str, email: str) -> dict[str, Any]:
    row = conn.execute("""SELECT a.account_id, a.failed_attempts, a.locked_until, a.disabled_at
        FROM gov_login_accounts a JOIN gov_login_account_principals l ON l.account_id=a.account_id
        WHERE a.email=%s AND l.scope_id=%s FOR UPDATE OF a""", (email, scope_id)).fetchone()
    if row is None:
        _fail("ACCOUNT_NOT_FOUND", "No login account with this email is linked to a person in this scope.")
    return row


def unlock_account(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """解除连续输错的锁定（ADR-0017）；账号要连着本 scope 里的人，审计记在本 scope。"""
    email = _email(args.email)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    conn.execute("UPDATE gov_login_accounts SET failed_attempts=0, locked_until=NULL WHERE account_id=%s",
                 (account["account_id"],))
    _audit(conn, args.scope_id, "login_account_unlocked", {"account_id": str(account["account_id"]),
                                                            "reason": args.reason}, args.actor)
    return {"account_id": account["account_id"], "was_locked_until": account["locked_until"]}


def disable_account(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """停用登录账号：之后登录不进任何 scope，设密码的码也不再收；已签的凭证不动，要收回另行吊销。"""
    email = _email(args.email)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    if account["disabled_at"] is not None:
        _fail("INVALID_STATE", "The login account is already disabled.")
    row = conn.execute("UPDATE gov_login_accounts SET disabled_at=clock_timestamp() WHERE account_id=%s"
                       " RETURNING disabled_at", (account["account_id"],)).fetchone()
    _audit(conn, args.scope_id, "login_account_disabled", {"account_id": str(account["account_id"]),
                                                            "reason": args.reason}, args.actor)
    return {"account_id": account["account_id"], "disabled_at": row["disabled_at"]}


def add_login_account(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """用飞书登录的新人（ADR-0023）：建没有密码的登录账号（邮箱已有账号就用它，但「第一次使用」建的、邮箱是本人自报的
    账号不用，迁移 0072），连上本 scope 里的这个人。
    能进哪家公司全看这条连接；第一次用飞书登录时按企业邮箱绑上飞书身份。不签码、不签凭证、不改角色。"""
    email = _email(args.email)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    principal = conn.execute("SELECT principal_type,active FROM gov_principals WHERE scope_id=%s AND principal_id=%s",
                             (args.scope_id, args.principal_id)).fetchone()
    if not principal or not principal["active"] or principal["principal_type"] != "human":
        _fail("PRINCIPAL_NOT_FOUND", "Login accounts link only to an existing active human principal in this scope.")
    account = conn.execute("SELECT account_id, disabled_at, email_self_reported FROM gov_login_accounts WHERE email=%s"
                           " FOR UPDATE", (email,)).fetchone()
    if account is not None and account["disabled_at"] is not None:
        _fail("INVALID_STATE", "The login account with this email is disabled.")
    if account is not None and account["email_self_reported"]:
        _fail("INVALID_STATE", "The login account with this email was self-registered at /oauth/enroll and its email was "
                               "never checked; after confirming it is the same person, use issue-invite.")
    taken = conn.execute("SELECT account_id FROM gov_login_account_principals WHERE scope_id=%s AND"
                         " (principal_id=%s OR account_id=%s)",
                         (args.scope_id, args.principal_id, account and account["account_id"])).fetchone()
    if taken is not None:
        _fail("INVALID_STATE", "This person, or this account, is already linked in this scope; issue-invite relinks.")
    created = account is None
    if created:
        account = conn.execute("INSERT INTO gov_login_accounts(email, password_set_at) VALUES (%s, NULL)"
                               " RETURNING account_id", (email,)).fetchone()
    level = "read" if args.read_only else "full"
    conn.execute("INSERT INTO gov_login_account_principals(scope_id,principal_id,account_id,access_level)"
                 " VALUES (%s,%s,%s,%s)", (args.scope_id, args.principal_id, account["account_id"], level))
    detail = {"account_id": str(account["account_id"]), "principal_id": args.principal_id, "access_level": level,
              "account_created": created}
    _audit(conn, args.scope_id, "login_account_added", {**detail, "reason": args.reason}, args.actor)
    return detail


def link_feishu(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """企业邮箱对不上的人：管理员把飞书身份 (tenant_key, union_id) 手工绑到本 scope 里连着人的登录账号。"""
    email = _email(args.email)
    tenant, union = args.tenant_key.strip(), args.union_id.strip()
    if not 0 < len(tenant) <= 200 or not 0 < len(union) <= 200:
        _fail("INVALID_REQUEST", "tenant_key and union_id must be 1–200 characters.")
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    held = conn.execute("SELECT account_id FROM gov_login_feishu_links WHERE account_id=%s"
                        " OR (tenant_key=%s AND union_id=%s)", (account["account_id"], tenant, union)).fetchone()
    if held is not None:
        _fail("INVALID_STATE", "This account, or this Feishu identity, is already linked; unlink-feishu first.")
    conn.execute("INSERT INTO gov_login_feishu_links(tenant_key,union_id,account_id,linked_via)"
                 " VALUES (%s,%s,%s,'control_plane')", (tenant, union, account["account_id"]))
    detail = {"account_id": str(account["account_id"]), "tenant_key": tenant, "union_id": union,
              "linked_via": "control_plane"}
    _audit(conn, args.scope_id, "login_feishu_linked", {**detail, "reason": args.reason}, args.actor)
    return detail


def unlink_feishu(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """解开登录账号的飞书绑定（换人、飞书账号出问题）：之后这个飞书身份登不进，下次可以重新绑。"""
    email = _email(args.email)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    row = conn.execute("DELETE FROM gov_login_feishu_links WHERE account_id=%s RETURNING tenant_key, union_id",
                       (account["account_id"],)).fetchone()
    if row is None:
        _fail("INVALID_STATE", "The login account has no Feishu link.")
    detail = {"account_id": str(account["account_id"]), "tenant_key": row["tenant_key"], "union_id": row["union_id"]}
    _audit(conn, args.scope_id, "login_feishu_unlinked", {**detail, "reason": args.reason}, args.actor)
    return detail


# 两家的 issuer 怎么写（ADR-0032）：Google 固定一个；Microsoft 带登录那个租户的 tid（个人账号是固定的消费者租户）。
_EXTERNAL_ISSUERS = {"google": re.compile(r"https://accounts\.google\.com"),
                     "microsoft": re.compile(r"https://login\.microsoftonline\.com/"
                                             r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/v2\.0")}


def link_external(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """把 Google 或 Microsoft 身份 (issuer, subject) 手工连到本 scope 里连着人的登录账号；issuer、subject 是登录页
    「还没连上 world 账号」时显示的那两串。一个账号每家最多连一个，一个外部身份只连一个账号。"""
    email = _email(args.email)
    issuer, subject = args.issuer.strip(), args.subject.strip()
    if not _EXTERNAL_ISSUERS[args.provider].fullmatch(issuer) or not 0 < len(subject) <= 255:
        _fail("INVALID_REQUEST", "issuer must be the provider's issuer as shown on the login page, and subject 1–255 "
                                 "characters.")
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    held = conn.execute("SELECT account_id FROM gov_login_external_links WHERE (account_id=%s AND provider=%s)"
                        " OR (provider=%s AND issuer=%s AND subject=%s)",
                        (account["account_id"], args.provider, args.provider, issuer, subject)).fetchone()
    if held is not None:
        _fail("INVALID_STATE", "This account already has a link for this provider, or this identity is linked to an "
                               "account; unlink-external first.")
    conn.execute("INSERT INTO gov_login_external_links(provider,issuer,subject,account_id,linked_via)"
                 " VALUES (%s,%s,%s,%s,'control_plane')", (args.provider, issuer, subject, account["account_id"]))
    detail = {"account_id": str(account["account_id"]), "provider": args.provider, "issuer": issuer,
              "subject": subject, "linked_via": "control_plane"}
    _audit(conn, args.scope_id, "login_external_linked", {**detail, "reason": args.reason}, args.actor)
    return detail


def unlink_external(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """解开登录账号在这一家的外部身份（换人、账号出问题）：之后这个身份登不进，下次可以重新连。"""
    email = _email(args.email)
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    account = _linked_account(conn, args.scope_id, email)
    row = conn.execute("DELETE FROM gov_login_external_links WHERE account_id=%s AND provider=%s"
                       " RETURNING issuer, subject", (account["account_id"], args.provider)).fetchone()
    if row is None:
        _fail("INVALID_STATE", "The login account has no link for this provider.")
    detail = {"account_id": str(account["account_id"]), "provider": args.provider, "issuer": row["issuer"],
              "subject": row["subject"]}
    _audit(conn, args.scope_id, "login_external_unlinked", {**detail, "reason": args.reason}, args.actor)
    return detail


def rotate_credential(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """为同一主体签发新凭证，访问级别沿用旧凭证；旧凭证在宽限期后过期，宽限期为 0 则立即吊销（先推进 auth_epoch）。"""
    inviting = getattr(args, "invite", False)
    grace = args.grace_minutes if args.grace_minutes is not None else (5 if inviting else 0)
    if inviting:
        if not getattr(args, "invite_file", None):
            _fail("INVALID_REQUEST", "--invite requires --invite-file.")
        _begin(conn, args.scope_id)
        _require_scope(conn, args.scope_id, lock=True)
        old = conn.execute("SELECT principal_id,label,access_level,issued_to,purpose FROM gov_credentials"
            " WHERE scope_id=%s AND credential_id=%s", (args.scope_id, args.credential_id)).fetchone()
        if not old:
            _fail("CREDENTIAL_NOT_FOUND", "No credential with this id exists in the scope.")
        return issue_invite(conn, argparse.Namespace(**(vars(args) | {
            "principal_id": str(old["principal_id"]), "label": old["label"], "read_only": old["access_level"] == "read",
            "issued_to": old["issued_to"], "purpose": old["purpose"], "grace_minutes": grace})))
    with _token_file(args.token_file) as write:
        _begin(conn, args.scope_id)
        _require_scope(conn, args.scope_id, lock=True)
        old = conn.execute(
            """SELECT credential_id, principal_id, label, access_level, issued_to, purpose FROM gov_credentials
               WHERE scope_id=%s AND credential_id=%s AND revoked_at IS NULL
                 AND (expires_at IS NULL OR expires_at > clock_timestamp()) FOR UPDATE""",
            (args.scope_id, args.credential_id)).fetchone()
        if old is None:
            _fail("CREDENTIAL_NOT_FOUND", "No current credential with this id exists in the scope.")
        if grace < 0:
            _fail("INVALID_REQUEST", "grace_minutes cannot be negative.")
        issued, token = _new_credential(conn, args.scope_id, str(old["principal_id"]), old["label"],
                                        args.expires_in_days, old["access_level"], old["issued_to"], old["purpose"])
        epoch = None
        if grace:
            conn.execute(
                """UPDATE gov_credentials SET expires_at = LEAST(COALESCE(expires_at, 'infinity'),
                                                                 clock_timestamp() + make_interval(mins => %s))
                   WHERE scope_id=%s AND credential_id=%s""", (grace, args.scope_id, args.credential_id))
        else:
            epoch = _advance_epoch(conn, args.scope_id)
            conn.execute("UPDATE gov_credentials SET revoked_at = clock_timestamp() WHERE scope_id=%s AND credential_id=%s",
                         (args.scope_id, args.credential_id))
        _audit(conn, args.scope_id, "credential_rotated", {
            "replaced_credential_id": args.credential_id, "credential_id": issued["credential_id"],
            "principal_id": str(old["principal_id"]), "grace_minutes": grace,
            "access_level": old["access_level"], "expires_at": issued["expires_at"], "auth_epoch": epoch,
            "issued_to": issued["issued_to"], "purpose": issued["purpose"],
            "reason": args.reason}, args.actor)
        _commit_then_write(conn, write, token, issued["credential_id"])
    return {**issued, "replaced_credential_id": args.credential_id, "auth_epoch": epoch, "token_file": args.token_file}


def revoke_credential(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """立即吊销一个凭证；先推进 auth_epoch，已过栅栏的在途事务提交之后吊销才生效。已吊销的再吊销是错误。"""
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id)
    epoch = _advance_epoch(conn, args.scope_id)
    row = conn.execute(
        """UPDATE gov_credentials SET revoked_at = clock_timestamp()
           WHERE scope_id=%s AND credential_id=%s AND revoked_at IS NULL
           RETURNING credential_id, principal_id, revoked_at""", (args.scope_id, args.credential_id)).fetchone()
    if row is None:
        _fail("CREDENTIAL_NOT_FOUND", "No unrevoked credential with this id exists in the scope.")
    _audit(conn, args.scope_id, "credential_revoked", {
        "credential_id": args.credential_id, "principal_id": str(row["principal_id"]), "auth_epoch": epoch,
        "reason": args.reason}, args.actor)
    return {**jsonable(dict(row)), "auth_epoch": epoch}


def set_credential_expiry(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """原地改当前有效凭证的到期时间，不换令牌；一次可改多个，有一个不是当前有效的就全不改。
    不推进 auth_epoch：只动当前有效的凭证，提交后它们仍有效（不过期，或至少还有一天），提交时不收回任何权限，撤权栅栏
    没有要等的；改短的到期是将来的自然过期，authenticate 每次请求都核 expires_at，同别的到期一样。"""
    _check_credential_terms(args.expires_in_days, None, None)
    try:
        ids = [str(UUID(value)) for value in args.credential_ids]
    except (TypeError, ValueError):
        _fail("INVALID_REQUEST", "Each credential_id must be a UUID.")
    if not ids or len(set(ids)) != len(ids):
        _fail("INVALID_REQUEST", "Name at least one credential, each once.")
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id, lock=True)
    current = {str(row["credential_id"]): row for row in conn.execute(
        """SELECT credential_id, principal_id, label, expires_at FROM gov_credentials
           WHERE scope_id=%s AND credential_id = ANY(%s::uuid[]) AND revoked_at IS NULL
             AND (expires_at IS NULL OR expires_at > clock_timestamp()) FOR UPDATE""",
        (args.scope_id, ids)).fetchall()}
    missing = [value for value in ids if value not in current]
    if missing:
        _fail("CREDENTIAL_NOT_FOUND", f"No current credential in the scope with id {', '.join(missing)}.")
    updated = {str(row["credential_id"]): row["expires_at"] for row in conn.execute(
        """UPDATE gov_credentials SET expires_at = CASE WHEN %s::int IS NULL THEN NULL
                                                      ELSE clock_timestamp() + make_interval(days => %s::int) END
           WHERE scope_id=%s AND credential_id = ANY(%s::uuid[]) RETURNING credential_id, expires_at""",
        (args.expires_in_days, args.expires_in_days, args.scope_id, ids)).fetchall()}
    credentials = []
    for value in ids:
        detail = jsonable({"credential_id": value, "principal_id": current[value]["principal_id"],
                           "previous_expires_at": current[value]["expires_at"], "expires_at": updated[value]})
        event = _audit(conn, args.scope_id, "credential_expiry_set", {**detail, "reason": args.reason}, args.actor)
        credentials.append({**detail, "label": current[value]["label"], "event_id": event})
    return {"scope_id": args.scope_id, "credentials": credentials}


def list_credentials(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """列出本 scope 的凭证：标识、级别、日期、使用采样与签发用途，不含摘要。"""
    _begin(conn, args.scope_id)
    _require_scope(conn, args.scope_id)
    days = getattr(args, "unused_for_days", None)
    if days is not None and days < 1:
        _fail("INVALID_REQUEST", "unused_for_days must be at least 1.")
    rows = conn.execute(
        """SELECT credential_id, principal_id, label, access_level, created_at, expires_at, revoked_at,
                  last_used_at, last_used_client, issued_to, purpose
             FROM gov_credentials
           WHERE scope_id=%s AND (%s::uuid IS NULL OR principal_id=%s::uuid)
             AND (%s::int IS NULL OR last_used_at IS NULL
                  OR last_used_at <= clock_timestamp()-make_interval(days => %s::int))
           ORDER BY created_at, credential_id""",
        (args.scope_id, args.principal_id, args.principal_id, days, days)).fetchall()
    return {"scope_id": args.scope_id, "credentials": jsonable([dict(row) for row in rows])}


def evidence_orphans(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """只读对账：对象存储里这家公司 gov/{scope}/ 下的证据版本，哪些没有 EvidenceAsset 修订引用（孤儿），
    哪些被引用却不在存储里（缺失）。

    孤儿来自上传第二段被拒（ADR-0006）或旧版本落库失败；Object Lock 保留期内删不掉，这里只列出。
    """
    from memory_service_runtime.config import env_value
    from . import evidence
    from .errors import GovernedError

    scope_id = args.scope_id
    _begin(conn, scope_id)
    _require_scope(conn, scope_id)
    referenced = {(row["key"], row["version_id"]) for row in conn.execute(
        """SELECT r.payload->>'key' AS key, r.payload->>'version_id' AS version_id
             FROM gov_object_revisions r
             JOIN gov_objects o ON o.scope_id=r.scope_id AND o.object_id=r.object_id
            WHERE r.scope_id=%s AND o.object_type='EvidenceAsset'""", (scope_id,)).fetchall()}
    stored: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        bucket = env_value("WORLD_OBJECT_STORE_BUCKET", required=True)
        with evidence.object_client() as client:
            for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=f"gov/{scope_id}/"):
                for item in page.get("Versions", []):
                    stored[(item["Key"], item["VersionId"])] = {"size": item.get("Size"),
                                                               "last_modified": item.get("LastModified")}
    except GovernedError as exc:
        _fail("EVIDENCE_UNAVAILABLE", exc.message)
    return {"scope_id": scope_id, "bucket": bucket, "stored_versions": len(stored),
            "referenced_versions": len(referenced),
            "orphans": [{"key": key, "version_id": version, **stored[(key, version)]}
                        for key, version in sorted(set(stored) - referenced)],
            "missing": [{"key": key, "version_id": version} for key, version in sorted(referenced - set(stored))]}


def set_company_name(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """设登录页「选公司」与 world_get_connection 给人看的公司名（A27）；tenant_id、company_id 不变。"""
    name = args.company_name
    if name != name.strip() or not 1 <= len(name) <= 200:
        _fail("INVALID_REQUEST", "--company-name must be 1-200 characters without surrounding whitespace.")
    _begin(conn, args.scope_id)
    previous = conn.execute("SELECT company_name FROM gov_scopes WHERE scope_id=%s FOR UPDATE",
                            (args.scope_id,)).fetchone()
    if previous is None:
        _fail("SCOPE_NOT_FOUND", "The named scope does not exist.")
    conn.execute("UPDATE gov_scopes SET company_name=%s WHERE scope_id=%s", (name, args.scope_id))
    _audit(conn, args.scope_id, "scope_company_name_set", {"previous": previous["company_name"], "company_name": name,
                                                            "reason": args.reason}, args.actor)
    return {"scope_id": args.scope_id, "company_name": name, "previous": previous["company_name"]}


TENANT_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
OPEN_TASK_STATES = ("queued", "retryable", "in_progress")


def rename_tenant(conn: psycopg.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """原地改 scope 的内部标识 tenant_id（A27）；scope_id、company_id、凭证与历史都不动，审计记下旧名。
    已是新名就不写（重跑安全）。scope 行锁与治理事务的栅栏是同一把，等在途动作提交。"""
    new = args.tenant_id
    if len(new) > 200 or not TENANT_NAME.fullmatch(new):
        _fail("INVALID_REQUEST", "--tenant-id must be lowercase letters and digits joined by single hyphens, 1-200 long.")
    _begin(conn, args.scope_id)
    row = conn.execute("SELECT tenant_id, company_id FROM gov_scopes WHERE scope_id=%s FOR UPDATE",
                       (args.scope_id,)).fetchone()
    if row is None:
        _fail("SCOPE_NOT_FOUND", "The named scope does not exist.")
    old = row["tenant_id"]
    report = {"scope_id": args.scope_id, "previous": old, "tenant_id": new}
    if old == new:
        return {**report, "status": "unchanged"}
    if old != args.expect_tenant_id:
        _fail("INVALID_STATE", f"The scope is now named {old!r}, not --expect-tenant-id.")
    # 冒烟只认 -smoke 结尾的 scope（deploy/world-02/smoke.py）：冒烟 scope 不能改掉它，别的 scope 不能改成它。
    if old.endswith("-smoke") != new.endswith("-smoke"):
        _fail("INVALID_REQUEST", "Only the smoke scope may be named *-smoke, and it must stay *-smoke.")
    if conn.execute("SELECT 1 FROM gov_scopes WHERE tenant_id=%s", (new,)).fetchone() is not None:
        _fail("INVALID_REQUEST", "Another scope already uses this tenant_id.")
    # 运行任务与回执的效果按 (tenant_id, company_id) 副本配对：没结束的任务、带效果的回执改名后会配不上。
    if conn.execute("SELECT 1 FROM runtime_tasks WHERE tenant_id=%s AND organization_id=%s AND state = ANY(%s) LIMIT 1",
                    (old, row["company_id"], list(OPEN_TASK_STATES))).fetchone() is not None:
        _fail("INVALID_STATE", "The scope has unfinished runtime tasks; wait until they finish.")
    if conn.execute("SELECT 1 FROM gov_action_receipts WHERE scope_id=%s AND jsonb_array_length(effect_task_ids) > 0"
                    " LIMIT 1", (args.scope_id,)).fetchone() is not None:
        _fail("INVALID_STATE", "The scope has receipts with effect tasks, which are matched by tenant_id.")
    if args.dry_run:
        return {**report, "status": "dry_run"}
    conn.execute("UPDATE gov_scopes SET tenant_id=%s WHERE scope_id=%s", (new, args.scope_id))
    _audit(conn, args.scope_id, "scope_tenant_renamed", {"previous": old, "tenant_id": new, "reason": args.reason},
           args.actor)
    return {**report, "status": "renamed"}


# ---------------------------------------------------------------------- main


def _expiry(parser: argparse.ArgumentParser) -> None:
    """凭证的有效期必须写明：天数，或显式声明永不过期（签发、轮换、改到期都用）。"""
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--expires-in-days", type=int)
    group.add_argument("--no-expiry", dest="expires_in_days", action="store_const", const=None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def base(name: str, **kwargs) -> argparse.ArgumentParser:
        p = sub.add_parser(name, **kwargs)
        p.add_argument("--actor", default="control-cli")
        return p

    p = base("install-profile")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--profile-json", default=None,
                   help="Profile JSON path; defaults to the bundled frozen profile-core fixture.")
    p.add_argument("--contract-file", default=None,
                   help="Path to the exact main-contract bytes named by action_contract_ref; "
                        "defaults to the bundled pinned contract artifact.")
    p.add_argument("--world-registry-file", default=None,
                   help="Path to the exact world registry JSON bytes named by world_registry_ref (World 0.2, 0.3).")
    p.add_argument("--reason", required=True)

    p = base("install-policy")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--domain-id", default=None)
    p.add_argument("--content-json", required=True)
    p.add_argument("--reason", required=True)

    p = base("install-activation-policy")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--domain-id", required=True)
    p.add_argument("--content-json", required=True)
    p.add_argument("--reason", required=True)

    p = base("set-registry")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--protocol-id", required=True)
    p.add_argument("--contract-version", required=True)
    p.add_argument("--content-json", required=True)
    p.add_argument("--reason", required=True)

    p = base("freeze-writes")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--protocol-id", required=True)
    p.add_argument("--contract-version", default=None,
                   help="Freeze only this contract version; omitted freezes every registered version.")
    p.add_argument("--reason", required=True)

    p = base("register-sentinel")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--domain-id", required=True)
    p.add_argument("--protocol-id", required=True)
    p.add_argument("--contract-version", required=True)
    p.add_argument("--profile-id", required=True)
    p.add_argument("--profile-revision", required=True)
    p.add_argument("--reason", required=True)

    p = base("backfill-legacy")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--reason", required=True)

    p = base("upgrade-world", help="把一个 world/0.2 的 scope 原地升级到 0.3，一个事务；--dry-run 只算不写")
    p.add_argument("--scope", dest="scope_id", required=True)
    p.add_argument("--to", required=True, help="目标契约版本，只能是 world/0.3")
    p.add_argument("--dry-run", action="store_true", help="同样的检查与计算，不写库，另列每个对象会映射成什么")

    text = ("装一版 scope 的结构策略（谁凭哪个位置可以加人、改角色、建域、开通登录）。第一次装就是把这个 scope 交给结构核心："
            "之后三个旧脚本 add_principals.py、change_roles.py、add_domains.py 在它上面被库拒绝")
    p = base("install-structure-policy", help=text, description=text)
    p.add_argument("--scope-id", required=True)
    p.add_argument("--content-json", required=True, help="结构策略内容（world-structure-policy/0.1）")
    p.add_argument("--reason", required=True)

    text = ("经控制面办一次结构变更（加人、改角色、建域、开通登录），只在已装结构策略的 scope 上。要能安全重试，先 --dry-run "
            "拿到请求，再用 --request-json 提交；同一份请求再提交是重放")
    p = base("structure-apply", help=text, description=text)
    p.add_argument("--scope-id", required=True)
    given = p.add_mutually_exclusive_group(required=True)
    given.add_argument("--change-json", help="要办的事（意图：add_principal，可带 login 同时开通登录；change_roles；"
                                              "create_domain；open_login），现场准备并提交")
    given.add_argument("--request-json", help="原样提交一份 --dry-run 得到的请求；不再带 --reason、--dry-run")
    p.add_argument("--reason", help="与 --change-json 一起给：为什么改，5–2000 字")
    p.add_argument("--dry-run", action="store_true", help="只准备：输出请求与这一片改之前、改之后的名册，不写库")

    text = ("装一版 scope 的读策略（world.read-policy/0.1）；第一次装就是开了读隔离。只接受对象全部绑在 world/0.3 的 "
            "scope；回退是再装一版 mode 为 shadow 的")
    p = base("install-read-policy", help=text, description=text)
    p.add_argument("--scope-id", required=True)
    p.add_argument("--content-json", required=True, help="读策略内容；schema_version（world.read-policy/0.1）与 mode（shadow 或 enforce）必填，其余不写取默认")
    p.add_argument("--reason", required=True)

    text = "给一个主体发一条读授权：整个 scope、一个域或一个对象，到期时刻必填"
    p = base("grant-read", help=text, description=text)
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True, help="拿到授权的主体")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--scope-wide", action="store_true", help="范围是整个 scope")
    target.add_argument("--domain-id", help="范围是这个域")
    target.add_argument("--object-id", help="范围是这个对象")
    p.add_argument("--level", required=True, choices=["stub", "formal", "full"])
    p.add_argument("--read-as", action="store_true", help="代读授权（R6）：只给 scope 级授权、只给 Agent")
    p.add_argument("--valid-until", required=True, help="到期时刻：带时区的 ISO 8601，须晚于现在")
    p.add_argument("--reason", required=True)

    p = base("revoke-read", help="撤销一条还在生效的读授权")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--grant-id", required=True)
    p.add_argument("--reason", required=True)

    p = base("list-read-grants", help="列出读授权，生效、到期、撤销的都在，每条带 status")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", default=None)

    p = base("read-policy-report", help="只读预演：每个主体在各域的读级别，以及 enforce 时会失去读权限的主体")
    p.add_argument("--scope-id", required=True)

    p = base("status")
    p.add_argument("--scope-id", required=True)

    text = "给还没有索引行的上下文包补上索引行（迁移 0070 之前落的、0.1 与 0.2 落的）；只补缺的，重跑收敛"
    p = base("backfill-context-pack-index", help=text, description=text)
    p.add_argument("--scope-id", "--scope", dest="scope_id", required=True)
    p.add_argument("--reason", required=True)

    text = "删掉早于 --older-than 的整个上下文包，索引行留下（ADR-0030）。默认只出计划，加 --apply 才删"
    p = base("purge-context-packs", help=text, description=text, allow_abbrev=False)
    p.add_argument("--scope-id", "--scope", dest="scope_id", required=True)
    p.add_argument("--older-than", default=f"{RETENTION_DAYS}d",
                   help=f"天数，例如 {RETENTION_DAYS}d（默认）；每次给，各 scope 可以不同")
    p.add_argument("--apply", action="store_true", help="真删；不带只出计划，不写库")
    p.add_argument("--reason", required=True)

    p = base("evidence-orphans", help="只读列出对象存储里没有修订引用的证据版本，以及被引用却缺失的版本")
    p.add_argument("--scope-id", required=True)

    p = base("issue-credential", help="签发 Bearer 凭证，只写进 --token-file（0600，不覆盖）")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--issued-to", help="接收方角色或接入维护方，不写个人姓名；旧记录未声明时为 null")
    p.add_argument("--purpose", help="本凭证的用途")
    p.add_argument("--read-only", action="store_true",
                   help="只读凭证：能读、能取上下文，提交、prepare、证据上传与场景事件一律 403（#161）")
    _expiry(p)
    p.add_argument("--token-file", required=True)
    p.add_argument("--reason", required=True)

    p = base("issue-invite", help="签 24 小时一次性本人邀请码，只写进 --invite-file")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--issued-to")
    p.add_argument("--purpose")
    p.add_argument("--read-only", action="store_true")
    p.add_argument("--grace-minutes", type=int, default=5)
    p.add_argument("--email", help="设密码用的码：这个人的登录邮箱（ADR-0017）；不带就是领凭证用的码")
    _expiry(p)
    p.add_argument("--invite-file", required=True)
    p.add_argument("--reason", required=True)

    for name, text in (("unlock-account", "解除登录账号连续输错的锁定"), ("disable-account", "停用登录账号")):
        p = base(name, help=text)
        p.add_argument("--scope-id", required=True)
        p.add_argument("--email", required=True)
        p.add_argument("--reason", required=True)

    p = base("set-company-name", help="设登录页「选公司」和 world_get_connection 显示的公司名；内部标识不变")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--company-name", required=True)
    p.add_argument("--reason", required=True)

    text = "原地改 scope 的内部标识 tenant_id；scope_id、company_id、凭证与历史不动。先 --dry-run"
    p = base("rename-tenant", help=text, description=text)
    p.add_argument("--scope-id", required=True)
    p.add_argument("--expect-tenant-id", required=True, help="现在的名字；对不上就拒绝，防止改错 scope")
    p.add_argument("--tenant-id", required=True, help="新名字：小写字母与数字，用单个连字符连")
    p.add_argument("--reason", required=True)
    p.add_argument("--dry-run", action="store_true", help="同样的检查，不写库")

    p = base("add-login-account", help="给本 scope 里的人建（或沿用）没有密码的登录账号并连上，用飞书登录（ADR-0023）")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True)
    p.add_argument("--email", required=True, help="这个人的 @example.com 企业邮箱，第一次飞书登录按它绑定")
    p.add_argument("--read-only", action="store_true")
    p.add_argument("--reason", required=True)

    p = base("link-feishu", help="把飞书身份手工绑到登录账号（企业邮箱对不上的人）")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--tenant-key", required=True)
    p.add_argument("--union-id", required=True, help="登录页「还没连上 world」时显示的那串")
    p.add_argument("--reason", required=True)

    p = base("unlink-feishu", help="解开登录账号的飞书绑定")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--reason", required=True)

    p = base("link-external", help="把 Google 或 Microsoft 身份手工连到登录账号（ADR-0032）")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--provider", required=True, choices=["google", "microsoft"])
    p.add_argument("--issuer", required=True, help="登录页「还没连上 world 账号」时显示的前一串")
    p.add_argument("--subject", required=True, help="同上，后一串")
    p.add_argument("--reason", required=True)

    p = base("unlink-external", help="解开登录账号在 Google 或 Microsoft 的连接")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--provider", required=True, choices=["google", "microsoft"])
    p.add_argument("--reason", required=True)

    p = base("rotate-credential", help="为同一主体签发新凭证，访问级别沿用旧凭证，旧凭证在宽限期后过期（0 为立即吊销）")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--credential-id", required=True)
    p.add_argument("--grace-minutes", type=int, default=None, help="普通轮换默认 0；--invite 默认 5")
    p.add_argument("--invite", action="store_true", help="只发邀请码，领取时才替换旧凭证")
    _expiry(p)
    files = p.add_mutually_exclusive_group(required=True)
    files.add_argument("--token-file")
    files.add_argument("--invite-file")
    p.add_argument("--reason", required=True)

    p = base("revoke-credential", help="立即吊销一个凭证")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--credential-id", required=True)
    p.add_argument("--reason", required=True)

    p = base("set-credential-expiry", help="原地改当前有效凭证的到期时间，不换令牌；可一次给多个 --credential-id")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--credential-id", dest="credential_ids", action="append", required=True)
    _expiry(p)
    p.add_argument("--reason", required=True)

    p = base("configure-source-service", help="按已批准来源创建 Agent 服务选择及有期限绑定；不发凭据或角色")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True)
    p.add_argument("--expected-version", required=True, type=int, help="当前服务绑定版本；首次为 0")
    p.add_argument("--choice-json", required=True, help="准确 SourceChoice JSON：来源、读/转存依据、历史与目标")
    p.add_argument("--valid-until", required=True, help="明确到期时刻，必须带时区")
    p.add_argument("--reviewer-id", required=True)
    p.add_argument("--maintainer-id", required=True)
    p.add_argument("--reason", required=True)

    p = base("disable-source-service", help="撤销服务选择的新写许可与未执行请求；保留历史和已作决定，区别于只停进程；主体继续受限")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", required=True)
    p.add_argument("--expected-version", required=True, type=int)
    p.add_argument("--reason", required=True)

    p = base("list-credentials", help="列出凭证的标识、主体、访问级别与日期，不含摘要")
    p.add_argument("--scope-id", required=True)
    p.add_argument("--principal-id", default=None)
    p.add_argument("--unused-for-days", type=int, help="只列未观测到使用、或最近 N 天未观测到使用的凭证（N >= 1）")

    args = parser.parse_args()
    handler = {
        "install-profile": install_profile,
        "install-policy": install_policy,
        "install-activation-policy": install_activation_policy,
        "set-registry": set_registry,
        "freeze-writes": freeze_writes,
        "register-sentinel": register_sentinel,
        "backfill-legacy": backfill_legacy,
        "upgrade-world": upgrade_world,
        "install-structure-policy": install_structure_policy,
        "structure-apply": structure_apply,
        "install-read-policy": install_read_policy,
        "grant-read": grant_read,
        "revoke-read": revoke_read,
        "list-read-grants": list_read_grants,
        "read-policy-report": read_policy_report,
        "status": status,
        "backfill-context-pack-index": backfill_context_pack_index,
        "purge-context-packs": purge_context_packs,
        "evidence-orphans": evidence_orphans,
        "issue-credential": issue_credential,
        "issue-invite": issue_invite,
        "rotate-credential": rotate_credential,
        "revoke-credential": revoke_credential,
        "set-credential-expiry": set_credential_expiry,
        "list-credentials": list_credentials,
        "configure-source-service": configure_source_service,
        "disable-source-service": disable_source_service,
        "unlock-account": unlock_account,
        "disable-account": disable_account,
        "set-company-name": set_company_name,
        "rename-tenant": rename_tenant,
        "add-login-account": add_login_account,
        "link-feishu": link_feishu,
        "unlink-feishu": unlink_feishu,
        "link-external": link_external,
        "unlink-external": unlink_external,
    }[args.command]
    try:
        with _connect() as conn:
            report = handler(conn, args)
        report = {"ok": True, "command": args.command, **jsonable(report)}
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        if report.get("status") == "partial":  # 已提交，但有一部分没做（purge-context-packs 跳过的包）：以 3 退出
            raise SystemExit(3)
    except ControlError as exc:
        print(json.dumps({"ok": False, "command": args.command,
                          "error": {"code": exc.code, "message": exc.message}},
                         ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2) from exc
    except (psycopg.Error, OSError) as exc:
        # Never echo connection details; only the exception class and SQLSTATE.
        sqlstate = getattr(exc, "sqlstate", None)
        print(json.dumps({"ok": False, "command": args.command,
                          "error": {"code": "CONTROL_PLANE_UNAVAILABLE",
                                    "message": f"{exc.__class__.__name__} sqlstate={sqlstate}"}},
                         ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
