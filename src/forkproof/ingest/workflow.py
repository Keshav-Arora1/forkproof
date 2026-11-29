"""Layer D: concurrent workflows as state graphs.

A workflow file declares actors (webhook handlers, retry workers, agents)
and the ordered steps each one runs::

    id: invoice_capture
    resources: {invoice: {status: unpaid}}
    actors:
      capture_worker:
        retry: ON_TIMEOUT        # a retry can overlap the original run
        steps:
          - {op: check, resource: invoice, field: status, skip_if: paid}
          - {op: effect, name: stripe.charge, idempotent: false}
          - {op: write, resource: invoice, field: status, value: paid}

Supported ops: ``check``, ``write``, ``effect``, ``lock``, ``unlock``.
"""
from __future__ import annotations

from typing import Any, Dict

from ..graph import Batch

RETRY_POLICIES_THAT_OVERLAP = {"ON_TIMEOUT", "EXPONENTIAL_BACKOFF", "ALWAYS_RETRY", "AT_LEAST_ONCE"}


def workflow_batch(spec: Dict[str, Any], source_path: str = "", rev: str = "base") -> Batch:
    prefix = "" if rev == "base" else f"{rev}|"
    wf_id = spec["id"]
    batch = Batch()
    w_uid = batch.node(f"{prefix}wf:{wf_id}", "WorkflowSpec", id=wf_id, source_path=source_path, rev=rev,
                       description=spec.get("description", ""))
    for rname, fields in (spec.get("resources") or {}).items():
        r_uid = batch.node(f"{prefix}res:{wf_id}:{rname}", "WorkflowResource", name=rname, workflow=wf_id, rev=rev,
                           initial=dict(fields or {}))
        batch.rel(w_uid, "HAS_RESOURCE", r_uid)
    for aname, adef in (spec.get("actors") or {}).items():
        retry = str(adef.get("retry", "NONE")).upper()
        instances = int(adef.get("instances", 2 if retry in RETRY_POLICIES_THAT_OVERLAP else 1))
        a_uid = batch.node(f"{prefix}actor:{wf_id}:{aname}", "WorkflowActor", name=aname, workflow=wf_id, retry=retry,
                           instances=instances, rev=rev)
        batch.rel(w_uid, "HAS_ACTOR", a_uid)
        prev = None
        for i, step in enumerate(adef.get("steps") or []):
            op = step["op"]
            s_uid = batch.node(
                f"{prefix}state:{wf_id}:{aname}:{i}", "WorkflowState",
                workflow=wf_id, actor=aname, idx=i, op=op, rev=rev,
                resource=step.get("resource", ""), field=step.get("field", ""),
                value=str(step.get("value", "")), skip_if=str(step.get("skip_if", "")),
                lock=step.get("lock", ""), effect=step.get("name", ""),
                state_name=f"{aname}.{i}:{op}{(' ' + step['name']) if step.get('name') else ''}",
                line=int(step.get("line", 0)),
            )
            if prev is None:
                batch.rel(a_uid, "FIRST_STATE", s_uid)
            else:
                batch.rel(prev, "NEXT_STATE", s_uid, retry_policy=retry)
            prev = s_uid
            if op in {"check", "write"} and step.get("resource"):
                rel = "READS" if op == "check" else "WRITES"
                batch.rel(s_uid, rel, f"{prefix}res:{wf_id}:{step['resource']}", field=step.get("field", ""))
            if op == "lock":
                l_uid = batch.node(f"{prefix}lock:{wf_id}:{step['lock']}", "ResourceLock", name=step["lock"], workflow=wf_id, rev=rev)
                batch.rel(s_uid, "ACQUIRES_LOCK", l_uid, order_rank=i)
            if op == "unlock":
                batch.rel(s_uid, "RELEASES_LOCK", f"{prefix}lock:{wf_id}:{step['lock']}")
            if op == "effect":
                e_uid = batch.node(f"{prefix}effect:{wf_id}:{step['name']}", "ExternalEffect", name=step["name"],
                                   idempotent=bool(step.get("idempotent", False)), workflow=wf_id, rev=rev)
                batch.rel(s_uid, "EMITS_EFFECT", e_uid, idempotency_key=str(step.get("idempotency_key", "") or ""))
    return batch
