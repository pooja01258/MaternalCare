"""Hindsight AI Memory Agent for MaternalCare.

Supports live Hindsight Cloud / self-hosted Hindsight server via `hindsight-client`
(or HTTP REST fallback) when `HINDSIGHT_API_KEY` / `HINDSIGHT_API_URL` are set,
and seamlessly falls back to a local SQLite-backed Hindsight-compatible memory
engine (`hindsight_memories` table) for offline/hackathon demos and tests.

Optionally uses Groq (`GROQ_API_KEY`) for LLM synthesis in `reflect()`, with a
deterministic grounded synthesizer when no LLM key is configured.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

try:
    from hindsight_client import Hindsight as _HindsightSDK  # type: ignore
except ImportError:  # pragma: no cover - optional runtime dependency
    _HindsightSDK = None

GLOBAL_BANK_ID = "facility:global"

_ENTITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("hypertension_risk", re.compile(r"\b(high bp|hypertension|bp\s*(1[4-9]\d|2\d\d)|preeclampsia|swelling|headache)\b", re.I)),
    ("anemia_risk", re.compile(r"\b(anemia|low hb|hb\s*[0-9](\.\d)?|hemoglobin|fatigue|iron|ifa)\b", re.I)),
    ("morning_preference", re.compile(r"\b(morning|9\s*am|10\s*am|11\s*am|before noon|early)\b", re.I)),
    ("afternoon_barrier", re.compile(r"\b(afternoon|evening|market day|tuesday|husband away|work)\b", re.I)),
    ("transport_barrier", re.compile(r"\b(transport|bus|auto|distance|rain|monsoon|road|far)\b", re.I)),
    ("home_visit_effective", re.compile(r"\b(home visit|visited|doorstep|in-person|asha visited)\b", re.I)),
    ("phone_unreachable", re.compile(r"\b(unreachable|switched off|no answer|missed call|wrong number)\b", re.I)),
    ("family_support", re.compile(r"\b(mother-in-law|husband|family|accompanied|sister)\b", re.I)),
    ("resolved_checkup", re.compile(r"\b(resolved|verified checkup|completed checkup|attended)\b", re.I)),
    ("escalated_14d", re.compile(r"\b(escalat|14-day|14 days|authority)\b", re.I)),
]
_REG_ID_RE = re.compile(r"\bMC-\d{4}-\d{4}\b", re.I)


def extract_entities(text: str) -> list[str]:
    """Extract clinical, behavioral, and identifier entities from memory text."""
    entities: list[str] = []
    for label, pattern in _ENTITY_PATTERNS:
        if pattern.search(text):
            entities.append(label)
    for reg_id in _REG_ID_RE.findall(text):
        upper_id = reg_id.upper()
        if upper_id not in entities:
            entities.append(upper_id)
    return entities


def _tokenize(text: str) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9]{3,}", text.lower())}


class HindsightMemoryAgent:
    """Persistent memory agent implementing Hindsight's retain / recall / reflect."""

    def __init__(self) -> None:
        self.api_url = os.environ.get("HINDSIGHT_API_URL", "https://api.hindsight.vectorize.io").rstrip("/")
        self.api_key = os.environ.get("HINDSIGHT_API_KEY", "").strip()
        self.groq_api_key = os.environ.get("GROQ_API_KEY", "").strip()
        self.groq_model = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
        self._sdk_client = None
        if self.api_key and _HindsightSDK is not None:
            try:
                self._sdk_client = _HindsightSDK(base_url=self.api_url, api_key=self.api_key)
            except Exception:
                self._sdk_client = None

    @property
    def mode(self) -> str:
        if self.api_key:
            return "hindsight_cloud"
        return "local_sqlite_hindsight"

    @property
    def llm_mode(self) -> str:
        return f"groq:{self.groq_model}" if self.groq_api_key else "grounded_local_synthesizer"

    def _remote_retain(self, bank_id: str, content: str) -> bool:
        if self._sdk_client is not None:
            try:
                self._sdk_client.retain(bank_id=bank_id, content=content)
                return True
            except Exception:
                return False
        if not self.api_key:
            return False
        try:
            req = urllib.request.Request(
                f"{self.api_url}/v1/default/banks/{bank_id}/memories",
                data=json.dumps({"items": [{"content": content}]}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def _remote_recall(self, bank_id: str, query: str, limit: int) -> list[dict[str, Any]] | None:
        if self._sdk_client is not None:
            try:
                res = self._sdk_client.recall(bank_id=bank_id, query=query)
                items = getattr(res, "results", []) or []
                return [
                    {
                        "id": idx + 1,
                        "type": getattr(item, "type", "experience"),
                        "text": getattr(item, "text", str(item)),
                        "entities": extract_entities(getattr(item, "text", str(item))),
                        "score": 1.0 - (idx * 0.05),
                        "created_at": getattr(item, "created_at", ""),
                    }
                    for idx, item in enumerate(items[:limit])
                ]
            except Exception:
                return None
        return None

    def _remote_reflect(self, bank_id: str, query: str) -> str | None:
        if self._sdk_client is not None:
            try:
                res = self._sdk_client.reflect(bank_id=bank_id, query=query)
                text = getattr(res, "text", None) or str(res)
                return text.strip() if text else None
            except Exception:
                return None
        return None

    def retain(
        self,
        conn: sqlite3.Connection,
        bank_id: str,
        content: str,
        memory_type: str = "experience",
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Store an observation/experience in Hindsight memory and mirror to SQLite."""
        cleaned = " ".join(content.strip().split())
        if not cleaned:
            return {"status": "skipped", "reason": "empty_content"}

        entities = extract_entities(cleaned)
        meta = metadata or {}
        now = created_at or datetime.now().isoformat(timespec="seconds")

        cur = conn.execute(
            """
            INSERT INTO hindsight_memories (bank_id, memory_type, content, entities, metadata, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (bank_id, memory_type, cleaned, json.dumps(entities), json.dumps(meta), now),
        )
        memory_id = cur.lastrowid
        conn.commit()

        remote_synced = self._remote_retain(bank_id, cleaned) if self.api_key else False
        count = conn.execute(
            "SELECT COUNT(*) FROM hindsight_memories WHERE bank_id = ?", (bank_id,)
        ).fetchone()[0]

        return {
            "status": "retained",
            "mode": self.mode,
            "remote_synced": remote_synced,
            "bank_id": bank_id,
            "memory_id": memory_id,
            "entities": entities,
            "interaction_count": count,
        }

    def recall(
        self,
        conn: sqlite3.Connection,
        bank_id: str,
        query: str,
        limit: int = 6,
        include_global: bool = True,
    ) -> dict[str, Any]:
        """Retrieve relevant memories using TEMPR-style semantic/keyword/entity/recency scoring."""
        if self.api_key:
            remote_items = self._remote_recall(bank_id, query, limit)
            if remote_items is not None and len(remote_items) > 0:
                return {"bank_id": bank_id, "mode": self.mode, "results": remote_items}

        banks = [bank_id]
        if include_global and bank_id != GLOBAL_BANK_ID:
            banks.append(GLOBAL_BANK_ID)

        placeholders = ",".join("?" for _ in banks)
        rows = conn.execute(
            f"""
            SELECT id, bank_id, memory_type, content, entities, metadata, created_at
            FROM hindsight_memories
            WHERE bank_id IN ({placeholders})
            ORDER BY created_at DESC, id DESC
            LIMIT 120
            """,
            tuple(banks),
        ).fetchall()

        query_tokens = _tokenize(query)
        query_entities = set(extract_entities(query))

        scored: list[tuple[float, dict[str, Any]]] = []
        total_rows = max(len(rows), 1)
        for idx, row in enumerate(rows):
            content = row["content"]
            row_tokens = _tokenize(content)
            row_entities = set(json.loads(row["entities"] or "[]"))

            token_overlap = len(query_tokens & row_tokens) / max(len(query_tokens), 1) if query_tokens else 0.25
            entity_overlap = len(query_entities & row_entities) * 0.45
            bank_boost = 0.35 if row["bank_id"] == bank_id else 0.0
            recency_boost = 0.25 * (1.0 - (idx / total_rows))

            score = round(token_overlap + entity_overlap + bank_boost + recency_boost, 3)
            scored.append(
                (
                    score,
                    {
                        "id": row["id"],
                        "bank_id": row["bank_id"],
                        "type": row["memory_type"],
                        "text": content,
                        "entities": sorted(row_entities),
                        "metadata": json.loads(row["metadata"] or "{}"),
                        "score": score,
                        "created_at": row["created_at"],
                    },
                )
            )

        scored.sort(key=lambda pair: (pair[0], pair[1]["created_at"], pair[1]["id"]), reverse=True)
        return {
            "bank_id": bank_id,
            "mode": self.mode,
            "results": [item for _, item in scored[:limit]],
        }

    def _call_groq(self, prompt: str) -> str | None:
        if not self.groq_api_key:
            return None
        payload = {
            "model": self.groq_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are MaternalCare's Hindsight Memory Copilot for healthcare staff and ASHA workers. "
                        "Use ONLY the recalled memories and patient context provided. Be concise, practical, "
                        "and cite specific remembered facts (dates, BP/Hb trends, outreach preferences). "
                        "Never invent clinical data."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 320,
        }
        try:
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.groq_api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"].strip()
        except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError):
            return None

    @staticmethod
    def maturity_stage(interaction_count: int) -> dict[str, str]:
        if interaction_count <= 1:
            return {
                "stage": "Interaction 1 — Cold Start",
                "badge": "Generic",
                "description": "Minimal history; recommendations rely on standard antenatal protocol.",
            }
        if interaction_count <= 4:
            return {
                "stage": f"Interaction {interaction_count} — Pattern Forming",
                "badge": "Adapting",
                "description": "Emerging behavioral & clinical signals are being linked across visits.",
            }
        return {
            "stage": f"Interaction {interaction_count} — Personalized Memory",
            "badge": "Learned",
            "description": "High-confidence personalized care & ASHA outreach strategy from longitudinal memory.",
        }

    def reflect(
        self,
        conn: sqlite3.Connection,
        bank_id: str,
        query: str,
        patient_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Synthesize higher-order guidance by reasoning over recalled memories."""
        recalled = self.recall(conn, bank_id, query, limit=6, include_global=True)
        memories = recalled["results"]
        bank_count = conn.execute(
            "SELECT COUNT(*) FROM hindsight_memories WHERE bank_id = ?", (bank_id,)
        ).fetchone()[0]
        maturity = self.maturity_stage(bank_count)

        if self.api_key:
            remote_answer = self._remote_reflect(bank_id, query)
            if remote_answer:
                return {
                    "bank_id": bank_id,
                    "mode": self.mode,
                    "llm_mode": "hindsight_reflect",
                    "maturity": maturity,
                    "interaction_count": bank_count,
                    "recalled_memories": memories,
                    "answer": remote_answer,
                }

        if self.groq_api_key and memories:
            mem_lines = "\n".join(f"- [{m['created_at']}] ({m['type']}) {m['text']}" for m in memories)
            ctx_line = json.dumps(patient_context) if patient_context else "None"
            llm_answer = self._call_groq(
                f"Query: {query}\n\nPatient Context: {ctx_line}\n\nRecalled Hindsight Memories:\n{mem_lines}"
            )
            if llm_answer:
                return {
                    "bank_id": bank_id,
                    "mode": self.mode,
                    "llm_mode": self.llm_mode,
                    "maturity": maturity,
                    "interaction_count": bank_count,
                    "recalled_memories": memories,
                    "answer": llm_answer,
                }

        # Deterministic, grounded reflection over recalled entities & memories
        all_entities: set[str] = set()
        for m in memories:
            all_entities.update(m.get("entities", []))

        recommendations: list[str] = []
        if "hypertension_risk" in all_entities:
            recommendations.append("Monitor BP closely (prior elevated BP/preeclampsia signals recalled); prioritize physician review.")
        if "anemia_risk" in all_entities:
            recommendations.append("Verify iron/folic acid (IFA) adherence and repeat hemoglobin check.")
        if "morning_preference" in all_entities:
            recommendations.append("Schedule checkups/calls in the morning window (9–11 AM) per remembered patient preference.")
        if "transport_barrier" in all_entities or "afternoon_barrier" in all_entities:
            recommendations.append("Account for transport/schedule barriers; coordinate ASHA doorstep follow-up or nearest PHC slot.")
        if "phone_unreachable" in all_entities and "home_visit_effective" in all_entities:
            recommendations.append("Phone outreach previously failed; prioritize an in-person ASHA home visit which succeeded before.")
        elif "phone_unreachable" in all_entities:
            recommendations.append("Phone unreachable in past attempts — dispatch ASHA worker for a physical home visit.")
        if "escalated_14d" in all_entities:
            recommendations.append("Case has 14-day escalation history; ensure a verified checkup is logged to close the loop.")

        if not memories:
            answer = (
                "No prior Hindsight memories found for this bank yet (cold start). "
                "Log a checkup, follow-up, or field observation to begin building personalized memory."
            )
        else:
            rec_text = " ".join(recommendations) if recommendations else (
                "Continue routine antenatal schedule and retain any new household or clinical preferences."
            )
            top_fact = memories[0]["text"]
            answer = (
                f"[{maturity['stage']}] Recalled {len(memories)} memory item(s). "
                f"Most relevant recent signal: \"{top_fact}\". "
                f"Recommended action: {rec_text}"
            )

        return {
            "bank_id": bank_id,
            "mode": self.mode,
            "llm_mode": self.llm_mode,
            "maturity": maturity,
            "interaction_count": bank_count,
            "recalled_memories": memories,
            "entities_detected": sorted(all_entities),
            "answer": answer,
        }

    def get_patient_brief(
        self,
        conn: sqlite3.Connection,
        patient: dict[str, Any],
        checkups: list[dict[str, Any]] | None = None,
        followups: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Generate a Hindsight-powered care & outreach brief for a patient."""
        bank_id = f"patient:{patient['registration_id']}"
        query = (
            f"Care risks, missed checkup reasons, outreach preferences, and next steps for "
            f"{patient['full_name']} ({patient['registration_id']}, status {patient['case_status']})"
        )
        ctx = {
            "registration_id": patient["registration_id"],
            "case_status": patient["case_status"],
            "checkup_count": len(checkups) if checkups is not None else None,
            "followup_count": len(followups) if followups is not None else None,
        }
        return self.reflect(conn, bank_id, query, patient_context=ctx)

    def get_authority_reflection(
        self, conn: sqlite3.Connection, escalated_cases: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Synthesize district-level patterns across escalated & overdue memories."""
        query = "Systemic reasons for 14-day escalations, missed checkups, transport barriers, and high-risk clusters"
        reflection = self.reflect(conn, GLOBAL_BANK_ID, query)
        total_memories = conn.execute("SELECT COUNT(*) FROM hindsight_memories").fetchone()[0]
        reflection["total_system_memories"] = total_memories
        reflection["escalated_count"] = len(escalated_cases)
        return reflection

    def get_learning_curve_demo(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        """Return 3 concrete patient examples illustrating Interaction 1 vs 5 vs 10+."""
        rows = conn.execute(
            """
            SELECT p.id, p.registration_id, p.full_name, p.case_status,
                   COUNT(hm.id) AS memory_count
            FROM patients p
            LEFT JOIN hindsight_memories hm ON hm.bank_id = ('patient:' || p.registration_id)
            GROUP BY p.id
            ORDER BY memory_count DESC, p.id ASC
            """
        ).fetchall()
        if not rows:
            return []

        low = min(rows, key=lambda r: r["memory_count"])
        mid_candidates = [r for r in rows if 2 <= r["memory_count"] <= 5]
        mid = mid_candidates[0] if mid_candidates else rows[len(rows) // 2]
        high = rows[0]

        seen_ids: set[int] = set()
        samples: list[dict[str, Any]] = []
        for candidate in (low, mid, high):
            if candidate["id"] in seen_ids:
                continue
            seen_ids.add(candidate["id"])
            brief = self.get_patient_brief(conn, dict(candidate))
            samples.append(
                {
                    "patient_id": candidate["id"],
                    "registration_id": candidate["registration_id"],
                    "full_name": candidate["full_name"],
                    "case_status": candidate["case_status"],
                    "memory_count": candidate["memory_count"],
                    "maturity": brief["maturity"],
                    "answer": brief["answer"],
                    "entities": brief.get("entities_detected", []),
                }
            )
        return samples

    def get_memory_stats(self, conn: sqlite3.Connection) -> dict[str, Any]:
        """Return summary statistics of Hindsight memory banks."""
        total = conn.execute("SELECT COUNT(*) FROM hindsight_memories").fetchone()[0]
        banks = conn.execute("SELECT COUNT(DISTINCT bank_id) FROM hindsight_memories").fetchone()[0]
        recent = conn.execute(
            """
            SELECT id, bank_id, memory_type, content, entities, created_at
            FROM hindsight_memories
            ORDER BY id DESC
            LIMIT 12
            """
        ).fetchall()
        return {
            "mode": self.mode,
            "llm_mode": self.llm_mode,
            "total_memories": total,
            "total_banks": banks,
            "recent_memories": [
                {
                    "id": r["id"],
                    "bank_id": r["bank_id"],
                    "memory_type": r["memory_type"],
                    "content": r["content"],
                    "entities": json.loads(r["entities"] or "[]"),
                    "created_at": r["created_at"],
                }
                for r in recent
            ],
        }


agent = HindsightMemoryAgent()
