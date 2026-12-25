"""In-memory diagnostic events. Never accept patient data, exception text, or URLs."""

from collections import deque
from threading import Lock

import requests

from wardlens.emr.base import (
    EMRCancelled,
    IncompleteFetchError,
    InterfaceChangedError,
    LoginError,
    RequestBudgetExceeded,
)

HINTS = {
    "location_missing": "選取的資料缺少可核對的完整床位。請回原系統確認病房與床號。",
    "ward_incomplete": "最新病房清單有缺漏或分頁，無法確認床位。請查原系統並下載診斷。",
    "ward_absent": "最新病房清單已找不到這位病人。請確認是否轉床或出院。",
    "ward_ambiguous": "最新病房清單有重複病歷或床位。請回原系統核對。",
    "ward_no_case": "最新病房清單缺住院序號。請回原系統確認本次住院並下載診斷。",
    "ward_scope": "複查結果無法確認為原病房。請核對原系統並下載診斷。",
    "no_table": "複查時找不到病人表格。請用病歷號單查並下載診斷。",
    "no_match": "複查沒有相符病歷。請回原系統核對目前名單。",
    "ambiguous": "同一病歷有多筆候選。請回原系統核對本次住院。",
    "incomplete_roster": "複查表有未辨識列或分頁。請用病歷號單查並下載診斷。",
    "transfer": "清單和複查的床位資料不一致，已暫停載入。請核對原系統，若未換床請下載診斷。",
    "name_changed": "姓名與最新名單不符。請停止使用這張卡，回原系統核對。",
    "case_changed": "住院序號不一致。請重新載入病人清單，核對是否轉床或再次住院。",
    "context_empty": "院內病歷頁沒有可讀內容。請核對原系統能否開啟。",
    "identity": "院內回應的身分與名單不符。請回原系統核對。",
    "case_missing": "住院選單沒有可核對的序號。請回原系統確認住院狀態。",
    "case_format": "住院選單格式未辨識。請下載診斷，勿沿用舊資料。",
    "case_multiple": "有多次住院，無法唯一辨識本次。請回原系統核對並下載診斷。",
    "case_closed": "只辨識到已結束的住院。請重新查詢目前住院清單。",
    "network": "院內連線沒有完成。請先確認原系統連線，再重讀一次。",
    "timeout": "院內讀取逾時。請先確認連線，稍後重讀一次。",
    "login": "院內連線失效。請先下載診斷，再重新登入。",
    "structure": "院內頁面結構無法辨識。請下載診斷。",
    "limit": "達本次讀取上限。請打開單床查房查看涵蓋範圍。",
    "empty": "未取得可讀資料。請確認原系統內容並下載診斷。",
    "incomplete": "未能完成核對。請回原系統核對名單並下載診斷。",
    "other": "讀取中斷。請下載診斷並核對原系統。",
    "cancelled": "本次讀取已取消。",
}

SOURCES = {
    "history_opd": "門診紀錄",
    "history_admission": "歷次入院",
    "history_medication": "歷次用藥",
    "history_progress": "住院病程",
    "profile": "基本資料",
    "vital_signs": "生命徵象",
    "medication": "用藥",
    "weight": "體重",
    "admission_note": "入院病歷",
    "progress_note": "病程",
    "treatment": "治療處置",
    "lab_cbc": "血球",
    "lab_chemistry": "生化",
    "lab_dchm": "一般生化",
    "lab_durin": "尿液常規",
    "report_index": "報告索引",
    "report": "報告明細",
    "lab_other": "其他檢驗",
}
STAGES = set(SOURCES) | {
    "doctor",
    "mine",
    "ward",
    "chart",
    "context",
    "selector",
    "load",
    "card",
    "urgent",
    "cache",
    "search",
}
EVENTS = set(HINTS) | {
    "begin",
    "ok",
    "partial",
    "empty_rows",
    "unparsed",
    "no_menu",
    "digits",
    "suffix",
    "prefix",
    "other_format",
    "fallback",
    "selected_current",
    "selected_unique",
    "reused",
    "form_only",
    "no_results",
    "multiple_tables",
    "unverified_empty",
    "refresh",
    "skipped",
    "interrupted",
    "row_layout",
    "form_layout",
    "separate_form",
    "ward_recheck",
    "bed_padding",
    "bed_unstructured",
    "encounter_only",
    "bed_compact",
    "location_conflict",
    "ward_result",
    "ward_confirmed",
}
COUNTS = {
    "rows",
    "skipped",
    "with_case",
    "with_bed",
    "pages",
    "tables",
    "options",
    "open",
    "closed",
    "unknown",
    "invalid",
    "candidates",
    "matches",
    "failures",
    "read",
    "warnings",
    "requests",
    "conflicts",
    "declared",
    "missing",
    "has_filter",
    "has_table",
    "has_chart",
    "has_bed",
    "has_ward",
    "ward_page",
    "ward_diff",
    "bed_diff",
    "selected_numeric",
    "returned_numeric",
    "decorated",
    "occupants",
    "has_case",
    "header_count",
    "data_rows",
    "forms",
    "chart_controls",
    "doctor_controls",
    "same_form",
    "separate_forms",
    "different_rows",
    "header_width",
    "doctor_header",
    "chart_header",
    "width_mismatch",
    "extra_cell",
    "missing_cell",
    "mixed_cell",
    "text_cell",
    "chart_conflict",
    "case_conflict",
    "no_key",
    "invalid_chart",
    "invalid_case",
    "unaligned",
    "bed_conflict",
    "cell_key",
    "input_key",
    "data_key",
    "link_key",
}


class IdentityMismatch(InterfaceChangedError):
    """An explicit identity check failed. Never retry by accepting a different stay."""


class ContextError(IncompleteFetchError):
    def __init__(self, reason):
        self.reason = reason if reason in HINTS else "incomplete"
        super().__init__(f"[{self.reason}] {HINTS[self.reason]}")


def reason_for(exc):
    if isinstance(exc, ContextError):
        return exc.reason
    for kind, reason in (
        (LoginError, "login"),
        (requests.Timeout, "timeout"),
        (requests.RequestException, "network"),
        (IdentityMismatch, "identity"),
        (InterfaceChangedError, "structure"),
        (IncompleteFetchError, "incomplete"),
        (RequestBudgetExceeded, "limit"),
        (EMRCancelled, "cancelled"),
    ):
        if isinstance(exc, kind):
            return reason
    return "other"


class FieldTrace:
    def __init__(self):
        self._lock = Lock()
        self._events = deque(maxlen=160)
        self._total = 0

    def add(self, stage, event, **counts):
        if stage not in STAGES or event not in EVENTS:
            return
        row = {"stage": stage, "event": event}
        row.update(
            {
                k: min(v, 9999)
                for k, v in counts.items()
                if k in COUNTS and type(v) is int and v >= 0
            }
        )
        with self._lock:
            self._events.append(row)
            self._total += 1

    def snapshot(self):
        with self._lock:
            return {
                "schema": 1,
                "earlier_events_dropped": self._total - len(self._events),
                "events": [dict(row) for row in self._events],
            }

    def clear(self):
        with self._lock:
            self._events.clear()
            self._total = 0
