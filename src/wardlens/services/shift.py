"""Bounded local shift queue. One worker owns the active EMR connection."""

from __future__ import annotations

import re
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from wardlens.emr.base import IncompleteFetchError, InterfaceChangedError, LoginError
from wardlens.emr.field import HINTS, SOURCES, ContextError, reason_for
from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary
from wardlens.security.deidentify import clean_clinical_headers
from wardlens.services.clinical_brief import clinical_brief
from wardlens.services.rounding import build_rounding_view

_CULTURE = re.compile(r"culture|培養|no growth", re.I)


def _culture(bundle):
    lines = []
    for record in bundle.records_of("report"):
        body = clean_clinical_headers(record.content)[0]
        if not _CULTURE.search(record.title + "\n" + body):
            continue
        stamp = record.observed_at
        when = (
            stamp.astimezone(EMR_TIMEZONE).strftime(
                "%Y/%m/%d" if record.observed_precision == "day" else "%Y/%m/%d %H:%M"
            )
            if stamp
            else "時間未確認"
        )
        status = {"final": "終報", "preliminary": "初報", "pending": "待報"}.get(
            record.status, "階段未核實"
        )
        excerpt = " ".join(body.split())
        lines.append(
            f"{status} · 報告 {when} · "
            + (excerpt[:180] + ("…" if len(excerpt) > 180 else "") or "內文未取得")
        )
    if lines:
        return lines[:3]
    if any(_CULTURE.search(r.content) for r in bundle.records_of("report_index")):
        return ["索引有培養相關字樣，未取得可核對的內文。"]
    return ["所讀來源未辨識到培養，送檢與報告狀態未知。"]


def summary(bundle, urgent=False):
    view = build_rounding_view(bundle, include_content=False)
    brief = clinical_brief(bundle, collapse_saline=not urgent)
    metrics, warnings = [], list(view["warnings"])
    # Scope notes and display-only reminders are not failed fetches.
    notices = list(brief["warnings"])
    info_prefix = ("回溯報告已讀取", "近期卡只讀", "用藥先顯示前 12 行")
    notices.extend(w for w in warnings if w.startswith(info_prefix))
    warnings = [w for w in warnings if not w.startswith(info_prefix)]
    coverage = bundle.coverage
    failed = [SOURCES[k] for k in coverage.get("failed_sources", []) if k in SOURCES]
    if coverage.get("report_failed") or coverage.get("report_skipped"):
        failed.append("報告明細")
    if failed:
        warnings.insert(0, "未完整取得 " + "、".join(failed) + "。請展開下方原因並核對原系統。")
    warnings = [
        w
        for w in warnings
        if not w.startswith(
            ("TPR 是本次住院來源", "近期卡限血球", "急查限 TPR", "合成資料僅用於功能測試")
        )
    ]
    rows = view["vitals"] + view["trends"]
    for row in rows:
        label = row["label"]
        if label not in {
            "T",
            "BP",
            "SBP",
            "DBP",
            "體重",
            "HR",
            "RR",
            "SpO₂",
            "WBC",
            "Hb",
            "PLT",
            "Cr",
            "K",
            "Na",
            "CRP",
            "ANC",
        }:
            continue
        point = row["latest_known"]
        tied = row["latest_conflicts"]
        history = []
        if row["chartable"]:
            # Repeated identical observations do not create additional graph endpoints.
            ordered = {item["timestamp"]: item for item in row["all_values"]}
            history = [
                {
                    "value": item["value"][:60],
                    "numeric": item["numeric"],
                    "timestamp": item["timestamp"],
                    "time": item["time"][:40],
                    "time_precision": item["time_precision"],
                }
                for item in list(ordered.values())[-8:]
            ]
        basis = {"report": "報告 ", "collection": "採檢 "}.get(row["time_basis"], "")
        note = ""
        if tied:
            count = row["latest_conflicts_count"]
            note = f"同時段 {count} 個值，先後不明，請核對原表" + (
                "（僅列五筆）" if count > 5 else ""
            )
            value = " / ".join(item["value"][:20] for item in tied)
            stamps = {item["timestamp"] for item in tied}
            clock = tied[0]["time"] if len(stamps) == 1 else tied[0]["timestamp"][:10]
            warnings.append(f"{label} {note}")
        elif point is None:
            warnings.append(f"{label} 未取得時間明確的量測，請查原文。")
            continue
        else:
            value, clock = point["value"][:60], point["time"]
            if not row["chronology_complete"]:
                note = "另有時間未明或衝突紀錄，請核對原表"
            elif row["values"] and point != row["values"][-1]:
                note = "較新列無結果，列出最近有值的一筆"
        detail = " · ".join(filter(None, (row["specimen"], row["method"])))
        metrics.append(
            {
                "label": label + (" · " + detail[:40] if detail else ""),
                "unit": row["unit"][:30],
                "value": value,
                "time": basis + clock[:40],
                "chartable": len(history) > 1,
                "history": history,
                "note": note,
            }
        )
    if not bundle.records_of("vital_signs") or not any(
        r["label"] in {"HR", "T", "BP", "SBP", "DBP", "SpO₂", "RR"} for r in view["vitals"]
    ):
        warnings.insert(0, "未取得可辨識的生命徵象。")
    if not view["trends"]:
        warnings.insert(0, "未取得可辨識的檢驗趨勢。")
    notes = [s[:200] for s in view["todos"][:3]] if view["todo_kind"] == "todo" else []
    if urgent:
        notes = ["用藥摘錄 · " + s[:150] for s in brief["medications"][:4]] or [
            "未取得可顯示的用藥。"
        ]
        notes.append("過敏及完整用藥須核對原始紀錄。")
    now = bundle.fetched_at.astimezone(EMR_TIMEZONE)
    start = now.replace(hour=18, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = min(now, start + timedelta(hours=14))
    temperatures = []
    for row in view["vitals"]:
        if row["label"] != "T" or row["unit"] not in {"°C", "℃", "C"} or row["has_time_conflict"]:
            continue
        for v in row["all_values"]:
            if (
                v["numeric"] is not None
                and v["time_precision"] in {"minute", "second"}
                and start <= datetime.fromisoformat(v["timestamp"]) <= end
            ):
                temperatures.append((v["numeric"], v["time"]))
    if temperatures:
        high, when = max(temperatures)
        notes.insert(0, f"昨 18:00 至今 {end:%H:%M} · 已讀最高 {high:g} °C（{when}）")
    else:
        notes.insert(0, "昨晚至今晨無可核對的 °C 觀測，請查原始紀錄。")
    return {
        "time": now.isoformat(),
        "notes": notes,
        "warnings": [s[:180] for s in warnings[:8]],
        "notices": [s[:220] for s in notices],
        "metrics": metrics[:18],
        "reports": [] if urgent else (brief["reports"][:4] or _culture(bundle)),
        "procedures": brief["procedures"][:3],
        "cached": False,
        "_extraction_counts": {
            "missing_panel_cells": sum(row["missing_count"] for row in rows),
            "latest_conflicts": sum(bool(row["latest_conflicts"]) for row in rows),
            "chartable_metrics": sum(item["chartable"] for item in metrics),
            "weight_values": sum(
                row["point_count"] for row in view["vitals"] if row["label"] == "體重"
            ),
        },
    }


@dataclass
class Task:
    patient_id: str
    patient: PatientSummary
    urgent: bool
    refresh: bool
    history: bool
    id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    status: str = "queued"
    todos: list = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    bundle: PatientBundle | None = None
    retried: bool = False

    def public(self):
        return {
            key: getattr(self, key)
            for key in ("id", "patient_id", "urgent", "status", "todos", "summary")
        }


class ShiftQueue:
    def __init__(self, session):
        self.session = session
        self.jobs = {}
        self.active = None
        self.working = False
        self.cache = None
        self.operator = ""
        self.counts = dict.fromkeys(
            (
                "reads",
                "reuse",
                "historical",
                "urgent",
                "blocked",
                "login_lost",
                "incomplete",
                "structure",
                "other_error",
                "partial",
                "cache_saved",
                "cache_failed",
                "cache_no_values",
                "cache_scope",
                "cache_unavailable",
                "cache_io_error",
                "missing_panel_cells",
                "latest_conflicts",
                "chartable_metrics",
                "weight_values",
            ),
            0,
        )

    def reset(self):
        self.jobs.clear()
        self.counts = dict.fromkeys(self.counts, 0)

    def state(self):
        return {"jobs": [j.public() for j in reversed(self.jobs.values())], "working": self.working}

    def enqueue(self, keys, urgent, refresh, history):
        from wardlens.services.session import UserError

        s = self.session
        if (
            not isinstance(keys, list)
            or not 1 <= len(keys) <= (1 if urgent else 3)
            or any(not isinstance(k, str) or k not in s.patients for k in keys)
            or len(set(keys)) != len(keys)
            or not s.adapter.logged_in
        ):
            raise UserError("請從目前清單選擇 1 至 3 床，急查限 1 床。")
        if history and (
            urgent or not self.cache or not self.cache.available or s.settings.demo_mode
        ):
            raise UserError("歷史暫存只適用已啟用的個人 Windows 帳戶。")
        for k in keys:
            p = s.patients[k]
            if (
                not p.ward
                or not p.bed
                or not p.histno
                or sum(other.location == p.location for other in s.patients.values()) != 1
            ):
                raise UserError("清單缺少病房、床號或床位重複，請重新查詢。")
        created = []
        for k in keys:
            pending = next(
                (
                    j
                    for j in self.jobs.values()
                    if j.patient_id == k
                    and j.status in {"queued", "running"}
                    and j.history == history
                ),
                None,
            )
            if pending:
                if urgent and pending.status == "queued":
                    pending.urgent = True
                continue
            created.append(Task(k, s.patients[k], urgent, refresh, history))
        waiting = [j for j in self.jobs.values() if j.status in {"running", "queued"}]
        if len(created) + len(waiting) > (4 if urgent else 3) or len(created) + len(self.jobs) > 60:
            raise UserError("同時最多 3 床加 1 床急查，每份清單最多 60 件。")
        for job in created:
            self.jobs[job.id] = job
        waiting_for_load = s.busy and s.job and s.job["kind"] == "load"
        if waiting_for_load:
            if urgent:
                s._cancel.set()
                s.status = "急查優先，已中止長期擷取，保留已收到的來源。"
        else:
            self.start_pending()
        return {"added": len(created)}

    def start_pending(self):
        if not self.working and any(j.status == "queued" for j in self.jobs.values()):
            self.working = True
            self.session._cancel.clear()
            threading.Thread(target=self._worker, daemon=True, name="wardlens-shift").start()

    def _worker(self):
        s = self.session
        while True:
            with s._lock:
                pending = [j for j in self.jobs.values() if j.status == "queued"]
                if s._closed or not pending:
                    self.active = None
                    self.working = False
                    return
                job = max(pending, key=lambda j: j.urgent)
                self.active = job
                job.status = "running"
                s._cancel.clear()
                if job.urgent:
                    self.counts["urgent"] += 1
            try:
                self._fetch(job)
            except Exception as exc:
                with s._lock:
                    if s._closed or job.status == "cancelled":
                        continue
                    expired = isinstance(exc, LoginError) or not s.adapter.logged_in
                    reason = (
                        "login_lost"
                        if expired
                        else "structure"
                        if isinstance(exc, InterfaceChangedError)
                        else "incomplete"
                        if isinstance(exc, IncompleteFetchError)
                        else "other_error"
                    )
                    self.counts[reason] += 1
                    code = "login" if expired else reason_for(exc)
                    s.trace.add("urgent" if job.urgent else "card", code)
                    for item in self.jobs.values():
                        if item is job or (expired and item.status == "queued"):
                            item.status = "blocked"
                            item.bundle = None
                            item.summary = {"reason": code, "warnings": [f"[{code}] {HINTS[code]}"]}
                            self.counts["blocked"] += 1

    def _fetch(self, j):
        s = self.session
        adapter = s.adapter
        stage = "urgent" if j.urgent else "card"
        s.trace.add(
            stage,
            "refresh" if j.refresh else "begin",
            has_case=int(bool(j.patient.case_no)),
            has_bed=int(bool(j.patient.bed and j.patient.ward)),
        )

        def bind(patient):
            if (
                patient.histno != j.patient.histno
                or not patient.case_no
                or patient.location != j.patient.location
                or (j.patient.case_no and patient.case_no != j.patient.case_no)
            ):
                raise ContextError("identity")
            s.patients[j.patient_id] = patient
            for other in self.jobs.values():
                if other.patient_id == j.patient_id and not other.patient.case_no:
                    other.patient = patient

        def publish(bundle):
            view = summary(bundle, j.urgent)
            view.pop("_extraction_counts", None)
            with s._lock:
                if j.status == "running" and not s._closed:
                    bind(bundle.patient)
                    j.summary = view

        def interrupt():
            with s._lock:
                return (
                    not j.urgent
                    and not j.retried
                    and any(x.urgent and x.status == "queued" for x in self.jobs.values())
                )

        with s._lock:
            prev = next(
                (
                    x
                    for x in reversed(self.jobs.values())
                    if x is not j
                    and x.patient_id == j.patient_id
                    and x.bundle
                    and x.status in {"complete", "partial"}
                    and not x.urgent
                    and datetime.now(UTC) - x.bundle.fetched_at < timedelta(minutes=10)
                ),
                None,
            )
        if j.history or (prev and not j.refresh and not j.urgent):
            verified = adapter.validate_shift(j.patient)
            with s._lock:
                if s._closed or j.status != "running":
                    return
                bind(verified)
                if j.history:
                    data = self.cache.load(self.operator, verified)
                    j.summary = {"warnings": ["未找到這次住院的有效暫存。請重新整理。"]}
                    j.status = "blocked"
                    if data:
                        j.summary = {
                            "cached": True,
                            "historical": True,
                            "time": data["fetched_at"],
                            "metrics": [
                                dict(
                                    v,
                                    time=("報告 " if v.get("time_basis") == "report" else "")
                                    + v["time"],
                                )
                                for v in data["values"]
                            ],
                            "notes": [],
                            "reports": [],
                            "warnings": ["僅歷史數值，非目前狀態。到期 " + data["expires_at"]],
                        }
                        j.status = "partial"
                        self.counts["historical"] += 1
                    return
                if prev.bundle.patient.local_key == verified.local_key:
                    j.bundle = prev.bundle
                    j.summary = dict(prev.summary, cached=True)
                    j.status = prev.status
                    s.trace.add("cache", "reused")
                    self.counts["reuse"] += 1
                    return
                raise ContextError("case_changed")
        bundle = adapter.fetch_shift(
            j.patient, urgent=j.urgent, on_vitals=publish, should_yield=interrupt
        )
        result = summary(bundle, j.urgent)
        with s._lock:
            if s._closed or j.status != "running":
                return
            bind(bundle.patient)
            if bundle.coverage.get("yielded"):
                j.summary = {}
                j.status = "queued"
                j.retried = True
                return
            self.counts["reads"] += 1
            extraction = result.pop("_extraction_counts", {})
            for key, number in extraction.items():
                self.counts[key] += number
            j.bundle = bundle
            j.summary = result
            j.status = "partial" if result["warnings"] or not bundle.records else "complete"
            s.trace.add(
                stage,
                "partial" if j.status == "partial" else "ok",
                conflicts=extraction.get("latest_conflicts"),
                missing=extraction.get("missing_panel_cells"),
                warnings=len(result["warnings"]),
                read=len(bundle.records),
                requests=bundle.coverage.get("requests"),
            )
            if j.status == "partial":
                self.counts["partial"] += 1
            if self.cache and not s.settings.demo_mode and not j.urgent:
                try:
                    saved = self.cache.save(self.operator, bundle)
                except Exception:
                    saved = False
                self.counts["cache_saved" if saved else "cache_failed"] += 1
                if not saved:
                    reason = getattr(self.cache, "save_status", "cache_io_error")
                    if reason not in {"cache_scope", "cache_unavailable", "cache_no_values"}:
                        reason = "cache_io_error"
                    self.counts[reason] += 1
                    detail = {
                        "cache_scope": "未能確認登入和住院範圍",
                        "cache_unavailable": "此 Windows 帳戶無法使用加密暫存",
                        "cache_no_values": "無符合單位、時間與身分限制的明確數值",
                        "cache_io_error": "保護或寫入檔案失敗",
                    }
                    result["warnings"].append("未寫入個人暫存，" + detail[reason] + "。")
