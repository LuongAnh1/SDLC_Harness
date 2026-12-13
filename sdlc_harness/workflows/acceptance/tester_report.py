"""Đối chiếu giải thích của người viết test với bằng chứng chạy trên baseline.

Workflow cần xác định điều kiện nào của test chưa thể thỏa trên code cũ.
Mỗi lời giải thích phải trỏ tới đúng check và quan sát thực sự có trong kết quả chạy.

    `observations` trích quan sát từ báo cáo → `evidence_index` lập chỉ mục
        → `validate_claims` đối chiếu tham chiếu và điều kiện được nêu

Tham chiếu không khớp hoặc thiếu căn cứ làm báo cáo bị từ chối trước khi dùng
để quyết định xử lý test."""

import base64
from hashlib import sha256
import json
import re

from ..execution.qa.evidence import _report_specs


def _witness(action):
    if "returned" not in action or "error" in action:
        return None
    calls = action.get("calls", [])
    if any(c.get("actor") == "[unverified]" or c.get("status") in {401, 403} for c in calls):
        return None
    proof = []
    for call in calls:
        if call.get("status") in {404, 405, 410, 501} and "body" in call:
            proof.append({k: call.get(k) for k in ("method", "path", "actor", "status", "body")})
        elif "rows" in call:
            rows = call["rows"]
            if rows == [] or (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                              and rows[0] and all(v is None for v in rows[0].values())):
                proof.append({"query": call["query"], "rows": rows})
    if not proof or any(isinstance(c.get("body"), dict) and c["body"].get("truncated") for c in proof):
        return None
    return {"action": action["name"], "observed": proof}


def observations(report):
    evidence, errors = {}, {}
    for spec in _report_specs(report["suites"]):
        for case in spec["tests"]:
            for result in case["results"]:
                previous = {}
                for attachment in result.get("attachments", []):
                    if attachment.get("name") != "acceptance-check":
                        continue
                    step = json.loads(base64.b64decode(attachment["body"], validate=True))
                    current = {}
                    for action in step.get("actions", []):
                        proof = _witness(action)
                        if proof:
                            key = sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()[:16]
                            evidence[key] = proof
                            current.setdefault(key, []).append(action["returned"])
                    if step["status"] == "error":
                        detail = step.get("detail", "")
                        candidates = {}
                        if result.get("status") == "passed" and detail.startswith("Error: Missing acceptance prerequisite: "):
                            candidates = current if step.get("actions") else previous
                        for check in step["ids"]:
                            errors.setdefault(check, []).append({"guard": detail, "candidates": candidates})
                    # Only the same test attempt may supply a prerequisite. Name an earlier producer explicitly.
                    for check in step["ids"]:
                        for key, values in current.items():
                            previous = {**previous, f"{check}/{key}": values}
    return {"evidence": evidence, "errors": errors}


def evidence_index(packet):
    index = {}
    for check, rows in packet["errors"].items():
        for row in rows:
            for ref in row["candidates"]:
                proof = packet["evidence"][ref.split("/")[-1]]
                entry = index.setdefault(ref, {**proof, "checks": []})
                if check not in entry["checks"]:
                    entry["checks"].append(check)
    return index


def _absent(value, field):
    for part in field.split("."):
        if isinstance(value, dict) and value.get("truncated") is True:
            return False
        if value in (None, "[undefined]", []):
            return True
        if not isinstance(value, dict):
            return False
        value = value.get(part)
    return value in (None, "[undefined]", [])


def validate_claims(groups, packet, assigned):
    if not isinstance(groups, list):
        raise ValueError("Expected a JSON array of tester findings")
    claims = {}
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("Expected a tester finding with checks, evidence, field and reason")
        checks, ref, field, reason = (group.get(k) for k in ("checks", "evidence", "field", "reason"))
        if (not isinstance(checks, list) or not checks or not isinstance(ref, str)
                or not isinstance(reason, str) or not reason.strip() or not isinstance(field, str)
                or not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", field)):
            raise ValueError("Each finding needs check IDs, an observed evidence ID, a returned field and a reason")
        for check in checks:
            if not isinstance(check, str) or check not in assigned or check in claims:
                raise ValueError(f"Unexpected or duplicate tester finding: {check}")
            rows = packet["errors"].get(check, [])
            if not rows or any(not (values := r["candidates"].get(ref)) or not all(_absent(v, field) for v in values)
                               for r in rows):
                raise ValueError(f"{check}: evidence or missing field does not match every blocked step")
            proof = packet["evidence"][ref.split("/")[-1]]
            if any(isinstance(c.get("body"), dict) and not _absent(c["body"], field) for c in proof["observed"]):
                raise ValueError(f"{check}: the raw response contains the reported missing field; inspect its mapping")
            claims[check] = {"evidence": ref, "field": field, "reason": reason,
                             "guards": [r["guard"] for r in rows]}
    return claims
