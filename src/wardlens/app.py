from __future__ import annotations

import argparse
import re
import threading
import tkinter as tk
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any

from wardlens import __version__
from wardlens.config import DEEP_PROFILES, DEFAULT_PROFILES, AppSettings, app_data_dir
from wardlens.developer import DeveloperSettingsDialog
from wardlens.emr.base import EMRError
from wardlens.emr.demo import DemoEMRAdapter
from wardlens.emr.vgh import VGHReadOnlyAdapter
from wardlens.llm.oauth import OpenRouterOAuth
from wardlens.llm.openrouter import OpenRouterError
from wardlens.llm.prompts import PromptBuilder
from wardlens.models import PatientBundle, PatientListResult, PatientSummary
from wardlens.preview import PreviewConfirmationDialog, PreviewReviewDialog
from wardlens.security.audit import HashOnlyAuditLog
from wardlens.security.deidentify import DataLeakRisk
from wardlens.security.outbound import PreviewBlocked
from wardlens.security.secrets import CredentialSecretStore, SecretStoreError
from wardlens.services.ai import AIWorkflowService, PreparedRequest
from wardlens.services.export import export_patient_list_csv, export_patient_list_docx
from wardlens.services.summary import render_bundle_overview
from wardlens.startup import install_tk_exception_handler, operation_error_detail
from wardlens.workspace import ClinicalWorkspace

WORKFLOW_LABELS = {
    "查房重點": "rounding",
    "Admission Note": "admission",
    "問選取病人": "qa",
}


class WardLensApp:
    def __init__(self, root: tk.Tk, *, force_demo: bool = False) -> None:
        self.root = root
        self.settings = AppSettings.load()
        if force_demo:
            self.settings.demo_mode = True
        self.settings.save()

        self.audit = HashOnlyAuditLog(app_data_dir() / "audit.jsonl")
        self.ai = AIWorkflowService(
            builder=PromptBuilder(overrides=self.settings.custom_prompts), audit=self.audit
        )
        self.oauth = OpenRouterOAuth()
        self.secret_store = CredentialSecretStore()
        self.adapter = self._new_adapter()
        self.patients: dict[str, PatientSummary] = {}
        self.bundles: dict[str, PatientBundle] = {}
        self.current_patient: PatientSummary | None = None
        self.current_bundle: PatientBundle | None = None
        self._current_tree_item = ""
        self.ai_prepared: PreparedRequest | None = None
        self.emergency_prepared: PreparedRequest | None = None
        self._session_api_key = ""
        self._busy = False
        self._cancel_event = threading.Event()
        self._clipboard_snapshot = ""
        self._developer_dialog: DeveloperSettingsDialog | None = None

        self._build_variables()
        self._configure_root()
        self._build_ui()
        self._apply_mode_state()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_variables(self) -> None:
        self.demo_var = tk.BooleanVar(value=self.settings.demo_mode)
        self.username_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.doctor_var = tk.StringVar()
        self.ward_var = tk.StringVar()
        self.histnos_var = tk.StringVar()
        self.status_var = tk.StringVar(value="尚未登入")
        self.list_status_var = tk.StringVar(value="尚未載入病人清單")
        self.selected_var = tk.StringVar(value="尚未選取病人")
        self.lookback_var = tk.StringVar(value=str(self.settings.lab_lookback_months))

        self.workflow_var = tk.StringVar(value="查房重點")
        self.profile_var = tk.StringVar(value="fast")
        self.ai_preview_status_var = tk.StringVar(value="按「送出 AI」會先引導檢查去識別資料。")
        self.ai_result_status_var = tk.StringVar(value="")

        self.emergency_profile_var = tk.StringVar(value="emergency_fast")
        self.emergency_format = tk.StringVar(value="brief")
        self.emergency_preview_status_var = tk.StringVar(value="按「送出 AI」會先引導檢查去識別資料。")
        self.emergency_mode_warning_var = tk.StringVar(value="急症第一輪建議 emergency_fast。")

        self.external_ai_var = tk.BooleanVar(value=self.settings.external_ai_enabled)
        self.policy_ack_var = tk.BooleanVar(value=self.settings.privacy_acknowledged)
        self.zdr_var = tk.BooleanVar(value=self.settings.require_zdr)
        self.developer_mode_var = tk.BooleanVar(value=self.settings.developer_mode)
        self.key_status_var = tk.StringVar(value="API key：尚未檢查")
        self.developer_status_var = tk.StringVar()

    def _configure_root(self) -> None:
        self.root.title(f"WardLens {__version__}｜住院查房助手")
        self.root.geometry("1320x820")
        self.root.minsize(1050, 680)
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Danger.TLabel", foreground="#a32121")
        style.configure("Muted.TLabel", foreground="#555555")
        style.configure("Title.TLabel", font=("Segoe UI", 14, "bold"))
        style.configure("Treeview", rowheight=25)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(outer)
        header.pack(fill=tk.X)
        ttk.Label(header, text="WardLens", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(
            header,
            text="唯讀擷取｜AI 草稿｜重大決策請核對原始病歷與院內流程",
            style="Danger.TLabel",
        ).pack(side=tk.LEFT, padx=(14, 0))
        ttk.Label(header, textvariable=self.status_var).pack(side=tk.RIGHT)

        self._build_login_bar(outer)

        body = ttk.Panedwindow(outer, orient=tk.HORIZONTAL)
        body.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        left = ttk.Frame(body, padding=(0, 0, 8, 0))
        right = ttk.Frame(body)
        body.add(left, weight=2)
        body.add(right, weight=5)
        self._build_patient_panel(left)
        self._build_notebook(right)

    def _build_login_bar(self, parent: ttk.Frame) -> None:
        frame = ttk.LabelFrame(parent, text="連線與清單", padding=8)
        frame.pack(fill=tk.X, pady=(8, 0))

        self.demo_check = ttk.Checkbutton(
            frame,
            text="合成資料 Demo",
            variable=self.demo_var,
            command=self._switch_mode,
        )
        self.demo_check.grid(row=0, column=0, padx=(0, 8), sticky="w")
        ttk.Label(frame, text="入口網帳號").grid(row=0, column=1, sticky="e")
        self.username_entry = ttk.Entry(frame, textvariable=self.username_var, width=14)
        self.username_entry.grid(row=0, column=2, padx=4)
        ttk.Label(frame, text="密碼").grid(row=0, column=3, sticky="e")
        self.password_entry = ttk.Entry(frame, textvariable=self.password_var, show="•", width=15)
        self.password_entry.grid(row=0, column=4, padx=4)
        ttk.Button(frame, text="登入", command=self._login).grid(row=0, column=5, padx=(4, 12))
        ttk.Button(frame, text="登出／清除", command=self._logout).grid(
            row=0, column=6, padx=(0, 12)
        )

        ttk.Separator(frame, orient=tk.VERTICAL).grid(row=0, column=7, sticky="ns", padx=4)
        ttk.Label(frame, text="醫師燈號").grid(row=0, column=8, sticky="e")
        ttk.Entry(frame, textvariable=self.doctor_var, width=11).grid(row=0, column=9, padx=4)
        ttk.Label(frame, text="病房").grid(row=0, column=10, sticky="e")
        ttk.Entry(frame, textvariable=self.ward_var, width=8).grid(row=0, column=11, padx=4)
        ttk.Button(frame, text="載入清單", command=self._search_patients).grid(
            row=0, column=12, padx=4
        )

        ttk.Label(frame, text="指定病歷號（逗號／空白分隔）").grid(
            row=1, column=1, columnspan=2, sticky="e", pady=(7, 0)
        )
        ttk.Entry(frame, textvariable=self.histnos_var, width=34).grid(
            row=1, column=3, columnspan=3, sticky="ew", padx=4, pady=(7, 0)
        )
        ttk.Label(
            frame,
            text="帳密只留在本次記憶體；不寫入設定檔。",
            style="Muted.TLabel",
        ).grid(row=1, column=8, columnspan=5, sticky="w", pady=(7, 0))
        frame.columnconfigure(3, weight=1)

    def _build_patient_panel(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="病人清單", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            parent, textvariable=self.list_status_var, style="Muted.TLabel", wraplength=370
        ).pack(fill=tk.X, pady=(2, 6))
        tree_frame = ttk.Frame(parent)
        tree_frame.pack(fill=tk.BOTH, expand=True)
        columns = ("location", "name", "histno", "age_sex")
        self.patient_tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", selectmode="browse"
        )
        for key, title, width in (
            ("location", "床位", 78),
            ("name", "姓名", 86),
            ("histno", "病歷號", 90),
            ("age_sex", "年齡／性別", 76),
        ):
            self.patient_tree.heading(key, text=title)
            self.patient_tree.column(key, width=width, minwidth=55, anchor="w")
        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.patient_tree.yview)
        self.patient_tree.configure(yscrollcommand=scrollbar.set)
        self.patient_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.patient_tree.bind("<<TreeviewSelect>>", self._patient_selected)
        self.patient_tree.bind("<Double-1>", lambda _event: self._load_selected_patient())

        actions = ttk.Frame(parent)
        actions.pack(fill=tk.X, pady=(8, 0))
        window_row = ttk.Frame(actions)
        window_row.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(window_row, text="檢驗／報告回溯（月）").pack(side=tk.LEFT)
        ttk.Combobox(
            window_row,
            textvariable=self.lookback_var,
            values=(1, 3, 6, 12, 24),
            state="readonly",
            width=5,
        ).pack(side=tk.LEFT, padx=5)
        ttk.Button(actions, text="載入選取病人資料", command=self._load_selected_patient).pack(
            fill=tk.X
        )
        row = ttk.Frame(actions)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(row, text="匯出 DOCX", command=lambda: self._export("docx")).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3)
        )
        ttk.Button(row, text="匯出 CSV", command=lambda: self._export("csv")).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0)
        )

    def _build_notebook(self, parent: ttk.Frame) -> None:
        notebook = ttk.Notebook(parent)
        notebook.pack(fill=tk.BOTH, expand=True)
        overview = ttk.Frame(notebook, padding=8)
        ai_tab = ttk.Frame(notebook, padding=8)
        emergency = ttk.Frame(notebook, padding=8)
        privacy = ttk.Frame(notebook, padding=8)
        browser_test = ttk.Frame(notebook, padding=8)
        notebook.add(overview, text="病人總覽")
        notebook.add(ai_tab, text="查房／病歷 AI")
        notebook.add(emergency, text="急症處置")
        notebook.add(privacy, text="隱私與模型")
        notebook.add(browser_test, text="瀏覽器測試")
        self._build_overview_tab(overview)
        self._build_ai_tab(ai_tab)
        self._build_emergency_tab(emergency)
        self._build_privacy_tab(privacy)
        self._build_browser_test_tab(browser_test)

    def _build_browser_test_tab(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="Selenium 前置相容性測試｜Edge / WebDriver", style="Title.TLabel").pack(anchor="w")
        ttk.Label(parent, wraplength=850, text=(
            "先檢查瀏覽器與驅動版本，再用新的暫時設定檔開啟本機合成頁，測試中文、18 列表格與動態更新。"
            "執行測試不登入醫院、不讀病歷或既有 cookies，也不替換目前擷取方式。\n"
            "首次可在自己的連網電腦按『從 Microsoft 準備驅動』下載一次，再將整個資料夾帶到院內；不需安裝。"
            "Microsoft 的驅動授權限制重新散布，因此公開下載包未內附驅動。\n"
            "版本不合或院內政策阻擋時，請儲存紀錄回傳。PASS 只代表這些相容性測試通過，尚未驗證院內登入與擷取。"
        )).pack(fill=tk.X, pady=10)
        actions = ttk.Frame(parent)
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="執行本機瀏覽器測試", command=self._run_browser_test).pack(side=tk.LEFT)
        ttk.Button(actions, text="從 Microsoft 準備驅動（需外網）", command=self._prepare_browser_driver).pack(side=tk.LEFT, padx=8)
        ttk.Button(actions, text="儲存診斷紀錄…", command=self._save_browser_report).pack(side=tk.LEFT, padx=8)
        self._browser_report_text = ""
        self.browser_result_text = ScrolledText(parent, wrap=tk.WORD, height=20)
        self.browser_result_text.pack(fill=tk.BOTH, expand=True, pady=10)
        self.browser_result_text.configure(state=tk.DISABLED)

    def _prepare_browser_driver(self) -> None:
        from wardlens.browser_probe import prepare_driver

        def task() -> str:
            try:
                return prepare_driver()
            except Exception as exc:
                raise ValueError("驅動準備失敗；請確認可連 Microsoft 官網、資料夾可寫入，或先回傳版本檢查紀錄。") from exc

        def success(version: str) -> None:
            self.status_var.set(f"已準備 Microsoft WebDriver {version}；可執行瀏覽器測試")

        self._run_async("正在從 Microsoft 下載並核對測試用驅動…", task, success)

    def _run_browser_test(self) -> None:
        from wardlens.browser_probe import report_text, run_browser_probe

        def success(report: dict) -> None:
            self._browser_report_text = report_text(report)
            self._replace_text(self.browser_result_text, self._browser_report_text)
            self.status_var.set(f"瀏覽器測試：{report['result']}；可儲存診斷紀錄")

        self._run_async("正在測試本機 Edge／WebDriver；可能開啟合成測試頁…", run_browser_probe, success)

    def _save_browser_report(self) -> None:
        if not self._browser_report_text:
            messagebox.showinfo("尚無紀錄", "請先執行瀏覽器測試。")
            return
        path = filedialog.asksaveasfilename(
            title="儲存瀏覽器診斷紀錄", defaultextension=".txt",
            initialfile="WardLens-Browser-Diagnostics.txt", filetypes=[("Text", "*.txt")],
        )
        if path:
            try:
                Path(path).write_text(self._browser_report_text, encoding="utf-8")
            except OSError:
                messagebox.showerror("儲存失敗", "無法寫入此位置，請另選資料夾。")

    def _build_overview_tab(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, textvariable=self.selected_var, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            parent,
            text="未載入／解析不到不等於沒有；每一筆都附來源 hash 與擷取警告。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(2, 6))
        self.overview_text = ScrolledText(parent, wrap=tk.WORD, font=("Consolas", 10))
        self.overview_text.pack(fill=tk.BOTH, expand=True)
        self._replace_text(self.overview_text, "請從左側選取病人，再按「載入選取病人資料」。")

    def _build_ai_tab(self, parent: ttk.Frame) -> None:
        controls = ttk.Frame(parent)
        controls.pack(fill=tk.X)
        ttk.Label(controls, text="工作").pack(side=tk.LEFT)
        workflow = ttk.Combobox(
            controls,
            textvariable=self.workflow_var,
            values=list(WORKFLOW_LABELS),
            state="readonly",
            width=16,
        )
        workflow.pack(side=tk.LEFT, padx=(4, 12))
        workflow.bind("<<ComboboxSelected>>", lambda _event: self._invalidate_ai_preview())
        ttk.Label(controls, text="模式／模型").pack(side=tk.LEFT)
        profile = ttk.Combobox(
            controls,
            textvariable=self.profile_var,
            values=("fast", "deep", "gemini_fast", "claude_second", "claude_deep", "gemini_deep"),
            state="readonly",
            width=18,
        )
        profile.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(
            controls,
            text="實際模型 ID／reasoning 請見「隱私與模型」；開發者模式可調整",
            style="Muted.TLabel",
        ).pack(side=tk.LEFT)

        self.ai_workspace = ClinicalWorkspace(
            parent, emergency=False, preview_status=self.ai_preview_status_var,
            on_change=self._invalidate_ai_preview,
            on_load=lambda: self._bring_in_context(self.ai_workspace),
            on_refresh=self._load_selected_patient, on_preview=self._prepare_ai,
            on_send=self._send_ai, on_copy=self._copy_ai_prompt, on_stop=self._cancel_generation,
        )
        self.ai_workspace.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        self.question_text = self.ai_workspace.question_text
        self.ai_result_text = self.ai_workspace.result_text

    def _build_emergency_tab(self, parent: ttk.Frame) -> None:
        ttk.Label(
            parent,
            text="若 peri-arrest、嚴重呼吸窘迫、休克、意識惡化或大出血：立即叫 senior／RRT／Code／ICU；不要等 AI。",
            style="Danger.TLabel",
            wraplength=980,
        ).pack(fill=tk.X)
        controls = ttk.Frame(parent)
        controls.pack(fill=tk.X, pady=6)
        ttk.Label(controls, text="模式").pack(side=tk.LEFT, padx=(0, 3))
        combo = ttk.Combobox(
            controls,
            textvariable=self.emergency_profile_var,
            values=(
                "emergency_fast",
                "deep",
                "claude_second",
                "gemini_fast",
                "claude_deep",
                "gemini_deep",
            ),
            state="readonly",
            width=18,
        )
        combo.pack(side=tk.LEFT)
        combo.bind("<<ComboboxSelected>>", lambda _event: self._emergency_profile_changed())
        for value,label in (("brief","極簡"),("full","完整 0–8"),("orders","醫囑草稿"),("call","SBAR 電話")):
            ttk.Radiobutton(controls, text=label, value=value, variable=self.emergency_format,
                            command=self._invalidate_emergency_preview).pack(side=tk.LEFT,padx=5)
        ttk.Label(
            parent,
            textvariable=self.emergency_mode_warning_var,
            style="Danger.TLabel",
        ).pack(anchor="w")

        self.emergency_workspace = ClinicalWorkspace(
            parent, emergency=True, preview_status=self.emergency_preview_status_var,
            on_change=self._invalidate_emergency_preview,
            on_load=lambda: self._bring_in_context(self.emergency_workspace),
            on_refresh=self._load_selected_patient, on_preview=self._prepare_emergency,
            on_send=self._send_emergency, on_copy=self._copy_emergency_prompt, on_stop=self._cancel_generation,
        )
        self.emergency_workspace.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        self.emergency_text = self.emergency_workspace.question_text
        self.emergency_result_text = self.emergency_workspace.result_text

    def _build_privacy_tab(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="雲端 AI 預設關閉", style="Title.TLabel").pack(anchor="w")
        text = (
            "WardLens 不會把 API key 寫死在 EXE。OpenRouter key 儲存在 Windows Credential Manager；"
            "院內 EMR 帳密只保留於目前登入 session。任何臨床文字送出前都會做 deterministic 去識別、"
            "顯示實際 payload，並核對 preview hash；但這不等於保證匿名，仍須院方核准。"
        )
        ttk.Label(parent, text=text, wraplength=940, justify=tk.LEFT).pack(fill=tk.X, pady=(6, 12))

        ttk.Checkbutton(
            parent,
            text="允許本程式連線外部 AI（OpenRouter）",
            variable=self.external_ai_var,
            command=self._save_privacy_settings,
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            parent,
            text="我已確認院內政策／病人資料使用權限，並會逐次檢查 outbound 預覽",
            variable=self.policy_ack_var,
            command=self._save_privacy_settings,
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            parent,
            text="強制 Zero Data Retention endpoint（fail closed）",
            variable=self.zdr_var,
            command=self._save_privacy_settings,
        ).pack(anchor="w", pady=3)

        key_row = ttk.Frame(parent)
        key_row.pack(fill=tk.X, pady=(15, 8))
        ttk.Button(
            key_row,
            text="用瀏覽器登入 OpenRouter（推薦）",
            command=self._connect_openrouter,
        ).pack(side=tk.LEFT)
        ttk.Button(
            key_row, text="從剪貼簿貼上一次", command=self._paste_api_key_from_clipboard
        ).pack(side=tk.LEFT, padx=8)
        ttk.Button(key_row, text="手動貼上…", command=self._set_api_key).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(key_row, text="移除本機 API key", command=self._delete_api_key).pack(
            side=tk.LEFT
        )
        ttk.Label(parent, textvariable=self.key_status_var, style="Muted.TLabel").pack(anchor="w")
        ttk.Button(
            parent,
            text="檢查連線／目前模型（不送病歷、不生成）",
            command=self._check_ai_connection,
        ).pack(anchor="w", pady=5)

        ttk.Separator(parent).pack(fill=tk.X, pady=12)
        developer_row = ttk.Frame(parent)
        developer_row.pack(fill=tk.X)
        ttk.Checkbutton(
            developer_row,
            text="啟用開發者模式",
            variable=self.developer_mode_var,
            command=self._toggle_developer_mode,
        ).pack(side=tk.LEFT)
        self.developer_button = ttk.Button(
            developer_row,
            text="調整模型／reasoning／tokens／prompts…",
            command=self._open_developer_settings,
        )
        self.developer_button.pack(side=tk.LEFT, padx=10)
        ttk.Label(developer_row, textvariable=self.developer_status_var, style="Muted.TLabel").pack(
            side=tk.LEFT
        )

        ttk.Label(parent, text="目前模型路由", style="Title.TLabel").pack(anchor="w", pady=(10, 0))
        self.model_box = ScrolledText(parent, height=7, wrap=tk.NONE, font=("Consolas", 9))
        self.model_box.pack(fill=tk.X, pady=(6, 0))
        self.model_box.configure(state=tk.DISABLED)
        self._refresh_model_summary()
        self._apply_developer_state()
        ttk.Label(
            parent,
            text=(
                f"EMR 全域上限：{self.settings.max_requests_per_minute} requests/min；"
                "回溯範圍可在左側調整，重新載入後生效；只載入選取病人。"
            ),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(10, 0))

    def _new_adapter(self):
        return DemoEMRAdapter() if self.settings.demo_mode else VGHReadOnlyAdapter(self.settings)

    def _switch_mode(self) -> None:
        if self._busy:
            self.demo_var.set(self.settings.demo_mode)
            return
        self._logout(silent=True)
        self.settings.demo_mode = self.demo_var.get()
        self.settings.save()
        self.adapter = self._new_adapter()
        self._apply_mode_state()
        self.status_var.set("Demo 模式" if self.settings.demo_mode else "真實院內模式：尚未登入")

    def _apply_mode_state(self) -> None:
        state = tk.DISABLED if self.demo_var.get() else tk.NORMAL
        self.username_entry.configure(state=state)
        self.password_entry.configure(state=state)

    def _login(self) -> None:
        username = self.username_var.get().strip()
        password = self.password_var.get()
        self.password_var.set("")

        def task() -> None:
            self.adapter.login(username, password)

        self._run_async(
            "正在登入…",
            task,
            lambda _result: self.status_var.set(
                "已登入（Demo）" if self.demo_var.get() else "已登入院內系統"
            ),
        )

    def _logout(self, *, silent: bool = False) -> None:
        if self._busy and not silent:
            messagebox.showwarning("工作進行中", "請等待目前工作完成或先停止生成。")
            return
        try:
            self.adapter.logout()
        except Exception:
            pass
        self._clear_clinical_state()
        self.username_var.set("")
        self.password_var.set("")
        self.status_var.set("已登出並清除記憶體資料")
        if not silent:
            messagebox.showinfo(
                "WardLens", "登入 session、病人清單、已載入病歷與 AI 預覽已從記憶體清除。"
            )

    def _clear_clinical_state(self) -> None:
        self.patients.clear()
        self.bundles.clear()
        self.current_patient = None
        self.current_bundle = None
        self._current_tree_item = ""
        self.ai_prepared = None
        self.emergency_prepared = None
        for item in self.patient_tree.get_children():
            self.patient_tree.delete(item)
        self.list_status_var.set("尚未載入病人清單")
        self.selected_var.set("尚未選取病人")
        self._replace_text(self.overview_text, "病人資料已清除。")
        self.ai_workspace.clear()
        self.emergency_format.set("brief")
        self.emergency_workspace.clear()
        self.ai_preview_status_var.set("尚未確認送出資料")
        self.emergency_preview_status_var.set("尚未確認送出資料")

    def _search_patients(self) -> None:
        if not self.adapter.logged_in:
            messagebox.showerror("尚未登入", "請先登入；Demo 模式可直接按登入。")
            return
        histnos = [
            value for value in re.split(r"[\s,，;；]+", self.histnos_var.get().strip()) if value
        ]

        def task() -> PatientListResult:
            return self.adapter.search_patients(
                doctor_id=self.doctor_var.get(),
                ward=self.ward_var.get(),
                histnos=histnos or None,
            )

        self._run_async("正在載入完整病人清單…", task, self._show_patient_list)

    def _show_patient_list(self, result: PatientListResult) -> None:
        self._clear_clinical_state()
        for index, patient in enumerate(result.patients, start=1):
            item = f"patient-{index}"
            self.patients[item] = patient
            self.patient_tree.insert(
                "",
                tk.END,
                iid=item,
                values=(
                    patient.location,
                    patient.name,
                    patient.histno,
                    " / ".join(value for value in (patient.age, patient.sex) if value),
                ),
            )
        declared = (
            f"／頁面宣告 {result.declared_total}" if result.declared_total is not None else ""
        )
        completeness = "完整" if result.complete else "不完整，請勿直接使用"
        warning = "；".join(result.warnings[:3])
        self.list_status_var.set(
            f"取得 {len(result.patients)} 人{declared}／{result.pages_fetched} 頁／{completeness}"
            + (f"｜{warning}" if warning else "")
        )
        self.status_var.set(f"清單已載入：{len(result.patients)} 人")

    def _patient_selected(self, _event: tk.Event[Any] | None = None) -> None:
        selection = self.patient_tree.selection()
        if not selection:
            return
        patient = self.patients.get(selection[0])
        if patient is None:
            return
        if patient == self.current_patient:
            return
        if self._busy:
            self._restore_patient_selection()
            messagebox.showwarning("工作進行中", "請等目前工作完成／停止後再切換病人，避免資料混用。")
            return
        if any(w.dirty or w.question_text.get("1.0", "end-1c").strip()
               for w in (self.ai_workspace, self.emergency_workspace)):
            if not messagebox.askyesno("切換病人", "切換會清除兩頁的資料草稿、問題與回答，避免帶入上一位病人。繼續？"):
                self._restore_patient_selection()
                return
        self._current_tree_item = selection[0]
        self.ai_workspace.clear()
        self.emergency_workspace.clear()
        self.current_patient = patient
        self.current_bundle = self.bundles.get(patient.local_key)
        display = self.current_bundle.patient if self.current_bundle else patient
        self.selected_var.set(
            f"{display.display_location or '床位未辨識'}｜{patient.name or patient.safe_label}｜{patient.age} {patient.sex}".strip()
        )
        if self.current_bundle is not None:
            self._replace_text(self.overview_text, render_bundle_overview(self.current_bundle))
            self._fill_workspaces(self.current_bundle)
        else:
            self._replace_text(self.overview_text, "尚未載入此病人的詳細資料；空白不代表沒有異常。")
        self._invalidate_ai_preview()
        self._invalidate_emergency_preview()

    def _restore_patient_selection(self) -> None:
        if self._current_tree_item and self.patient_tree.exists(self._current_tree_item):
            self.patient_tree.selection_set(self._current_tree_item)
        else:
            self.patient_tree.selection_remove(self.patient_tree.selection())

    def _fill_workspaces(self, bundle: PatientBundle) -> None:
        self.ai_workspace.load_bundle(bundle)
        self.emergency_workspace.load_bundle(bundle)

    def _bring_in_context(self, workspace: ClinicalWorkspace) -> None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成。")
            return
        if self.current_bundle is None:
            self._load_selected_patient()
            return
        if workspace.dirty and not messagebox.askyesno("取代資料草稿", "這會取代此頁已編輯的資料框；問題保留。繼續？"):
            return
        workspace.load_bundle(self.current_bundle)

    def _load_selected_patient(self) -> None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成。")
            return
        if self.current_patient is None:
            messagebox.showerror("未選取病人", "請先從左側清單選取病人。")
            return
        if any(w.dirty for w in (self.ai_workspace, self.emergency_workspace)):
            if not messagebox.askyesno("重新抓取資料", "成功載入後會取代兩頁已編輯的資料框；問題保留。繼續？"):
                return
        patient = self.current_patient
        self.settings.lab_lookback_months = int(self.lookback_var.get())
        self.settings.save()

        def task() -> PatientBundle:
            return getattr(self.adapter, "fetch_rounds", self.adapter.fetch_patient_bundle)(patient)

        def success(bundle: PatientBundle) -> None:
            self.bundles[patient.local_key] = bundle
            if self.current_patient != patient:
                self.status_var.set("已載入先前選取病人；請重新選取以查看。")
                return
            self.current_bundle = bundle
            self.selected_var.set(
                f"{bundle.patient.display_location or '床位未辨識'}｜{patient.name or patient.safe_label}｜{patient.age} {patient.sex}".strip()
            )
            self._fill_workspaces(bundle)
            self._replace_text(self.overview_text, render_bundle_overview(bundle))
            self.status_var.set(
                f"已載入選取病人：{len(bundle.records)} 個來源／{len(bundle.warnings)} 個警告"
            )
            self._invalidate_ai_preview()
            self._invalidate_emergency_preview()

        self._run_async("正在以唯讀方式載入選取病人…", task, success, phase="load-patient")

    def _export(self, kind: str) -> None:
        if not self.patients:
            messagebox.showerror("無清單", "請先載入病人清單。")
            return
        if not messagebox.askyesno(
            "確認匯出可識別資料",
            "匯出檔包含姓名、病歷號與床位。請只存放於院方允許的位置，並於使用後依院內規範刪除。繼續？",
        ):
            return
        extension = ".docx" if kind == "docx" else ".csv"
        path_text = filedialog.asksaveasfilename(
            defaultextension=extension,
            filetypes=[("Word document", "*.docx")] if kind == "docx" else [("CSV", "*.csv")],
            initialfile=f"WardLens_patient_list{extension}",
        )
        if not path_text:
            return
        path = Path(path_text)
        patients = list(self.patients.values())
        try:
            if kind == "docx":
                export_patient_list_docx(
                    patients, self.bundles, path, doctor_id=self.doctor_var.get()
                )
            else:
                export_patient_list_csv([
                    self.bundles[p.local_key].patient if p.local_key in self.bundles else p
                    for p in patients
                ], path)
        except Exception as exc:
            self._show_error(exc)
            return
        messagebox.showinfo("匯出完成", f"已儲存：{path}")

    def _prepare_ai(self) -> None:
        if not self.ai_workspace.context() and not self.question_text.get("1.0", "end-1c").strip():
            messagebox.showerror("缺少資料", "請先在資料框貼上／帶入病人資料，或輸入問題。")
            return
        workflow = WORKFLOW_LABELS[self.workflow_var.get()]
        question = self.question_text.get("1.0", tk.END).strip()
        self._invalidate_ai_preview()
        self.ai_prepared = self._prepare_with_review(
            workflow,
            bundle=self.ai_workspace.bundle,
            question=question,
            context_text=self.ai_workspace.context(),
        )
        if self.ai_prepared is None:
            return
        self.ai_preview_status_var.set(
            f"預覽已確認（已移除 {self.ai_prepared.preview.replacement_count} 個識別項）；可送出或複製。"
        )

    def _prepare_emergency(self) -> None:
        event_text = self.emergency_text.get("1.0", tk.END).strip()
        self._invalidate_emergency_preview()
        self.emergency_prepared = self._prepare_with_review(
            "emergency",
            bundle=self.emergency_workspace.bundle,
            emergency_text=event_text,
            emergency_mode=self.emergency_format.get(),
            context_text=self.emergency_workspace.context(),
        )
        if self.emergency_prepared is None:
            return
        self.emergency_preview_status_var.set(
            f"預覽已確認（已移除 {self.emergency_prepared.preview.replacement_count} 個識別項）；可送出或複製。"
        )

    def _prepare_with_review(
        self,
        workflow: str,
        *,
        bundle: PatientBundle | None,
        **inputs: str,
    ) -> PreparedRequest | None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成。")
            return None
        self._busy = True
        try:
            try:
                prepared = self.ai.prepare(workflow, bundle=bundle, **inputs)
            except PreviewBlocked as blocked:
                self.status_var.set("預覽待修正：疑似識別碼；目前沒有送出資料")
                patient = bundle.patient if bundle else None
                dialog = PreviewReviewDialog(
                    self.root,
                    blocked=blocked,
                    patient=patient,
                    recheck=lambda text: self.ai.prepare_reviewed(
                        text,
                        workflow=workflow,
                        patient=patient,
                        source_fetched_at=bundle.fetched_at if bundle else None,
                    ),
                )
                self.root.wait_window(dialog.window)
                prepared = dialog.result
            if prepared is not None:
                confirmation = PreviewConfirmationDialog(self.root, prepared=prepared)
                self.root.wait_window(confirmation.window)
                if not confirmation.approved:
                    prepared = None
            self.status_var.set(
                "本機預覽已確認；尚未送出資料" if prepared else "尚未確認預覽；未送出任何資料"
            )
            return prepared
        except Exception as exc:
            self._show_error(exc)
            return None
        finally:
            self._busy = False

    def _send_ai(self) -> None:
        if self.ai_prepared is None:
            self._prepare_ai()
        if self.ai_prepared is not None:
            self._send_prepared(self.ai_prepared, self.profile_var.get(), self.ai_result_text)

    def _send_emergency(self) -> None:
        if self.emergency_prepared is None:
            self._prepare_emergency()
        if self.emergency_prepared is None:
            return
        self._send_prepared(
            self.emergency_prepared,
            self.emergency_profile_var.get(),
            self.emergency_result_text,
        )

    def _send_prepared(
        self, prepared: PreparedRequest | None, profile_key: str, output: ScrolledText
    ) -> None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成或先停止生成。")
            return
        if prepared is None:
            messagebox.showerror(
                "尚未預覽", "請先檢查送出資料；修改輸入後也必須重新確認。"
            )
            return
        if not self._cloud_allowed():
            return
        api_key = self._get_api_key()
        if not api_key:
            messagebox.showerror("缺少 API key", "請到「隱私與模型」設定 OpenRouter API key。")
            return
        profile = self.settings.profile(profile_key)
        if prepared.workflow == "emergency" and profile_key in DEEP_PROFILES:
            if not messagebox.askyesno(
                "慢速複核模式",
                "這是較慢的第二輪複核，不適合等待中的急救第一輪。已先完成床邊處置並叫支援，仍要使用此模式？",
            ):
                return
        snapshot_note = ""
        if prepared.source_fetched_at is not None:
            fetched_at = prepared.source_fetched_at
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=UTC)
            age_minutes = max(
                0,
                int((datetime.now(UTC) - fetched_at.astimezone(UTC)).total_seconds() / 60),
            )
            snapshot_note = f"\n資料 snapshot 約 {age_minutes} 分鐘前擷取。"
            if age_minutes >= 15 and not messagebox.askyesno(
                "病人資料可能已過時",
                f"這份 snapshot 已約 {age_minutes} 分鐘。建議先重新載入病人資料；仍要送出舊 snapshot？",
            ):
                return
        if not messagebox.askyesno(
            "確認送出",
            f"即將把剛確認的去識別資料與背景 prompt 送至 OpenRouter，模型為 {profile.model}。\n\n"
            f"去識別內容仍可能具有再識別風險；請確認預覽與院內授權。{snapshot_note}\n繼續？",
        ):
            return
        banner = (
            "【AI 急症 cognitive aid 草稿｜可能不完整｜不得延誤叫支援或直接當醫囑】\n\n"
            if prepared.workflow == "emergency"
            else "【AI 草稿｜尚未核對來源｜不得直接貼回病歷或當成醫囑】\n\n"
        )
        self._replace_text(output, banner)
        self._cancel_event.clear()
        self._busy = True
        self.ai_workspace.set_busy(True)
        self.emergency_workspace.set_busy(True)
        require_zdr = self.zdr_var.get()
        self.status_var.set(f"正在生成：{profile.label}…")

        def worker() -> None:
            try:
                stream = self.ai.stream(
                    api_key,
                    prepared,
                    profile,
                    require_zdr=require_zdr,
                )
                last_provider = ""
                try:
                    for event in stream:
                        if self._cancel_event.is_set():
                            stream.close()
                            self.root.after(0, lambda: self.status_var.set("生成已由使用者停止"))
                            return
                        if event.delta:
                            self.root.after(
                                0, lambda text=event.delta: self._append_text(output, text)
                            )
                        if event.provider_name:
                            last_provider = event.provider_name
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass
                self.root.after(
                    0,
                    lambda: self.status_var.set(
                        f"生成完成｜{profile.model}"
                        + (f"｜{last_provider}" if last_provider else "")
                    ),
                )
            except Exception as exc:
                if self._cancel_event.is_set():
                    self.root.after(0, lambda: self.status_var.set("生成已由使用者停止"))
                else:
                    self.root.after(
                        0,
                        lambda error=exc: self._handle_stream_error(error, output),
                    )
            finally:
                self.root.after(0, self._mark_idle)

        threading.Thread(target=worker, daemon=True, name="wardlens-llm").start()

    def _copy_ai_prompt(self) -> None:
        if self.ai_prepared is None:
            self._prepare_ai()
        if self.ai_prepared is None:
            return
        self._copy_prepared(self.ai_prepared)

    def _copy_emergency_prompt(self) -> None:
        if self.emergency_prepared is None:
            self._prepare_emergency()
        if self.emergency_prepared is None:
            return
        self._copy_prepared(self.emergency_prepared)

    def _copy_prepared(self, prepared: PreparedRequest | None) -> None:
        if prepared is None:
            messagebox.showerror("尚未預覽", "請先建立並閱讀去識別 outbound 預覽。")
            return
        if not self.policy_ack_var.get():
            messagebox.showerror(
                "尚未確認政策", "請先在「隱私與模型」確認院內政策與 outbound 預覽責任。"
            )
            return
        if not messagebox.askyesno(
            "複製去識別 input",
            "剪貼簿可能透過 Windows／手機雲端同步。程式會在設定秒數後嘗試清除，但無法撤回已同步內容。繼續？",
        ):
            return
        try:
            self.ai.record_copy(prepared)
            self.root.clipboard_clear()
            self.root.clipboard_append(prepared.preview.text)
            self.root.update_idletasks()
            self._clipboard_snapshot = prepared.preview.text
            self.root.after(
                self.settings.clipboard_clear_seconds * 1000, self._clear_clipboard_if_unchanged
            )
        except Exception as exc:
            self._show_error(exc)
            return
        self.status_var.set(
            f"已複製去識別 input；約 {self.settings.clipboard_clear_seconds} 秒後嘗試清除"
        )

    def _clear_clipboard_if_unchanged(self) -> None:
        if not self._clipboard_snapshot:
            return
        try:
            if self.root.clipboard_get() == self._clipboard_snapshot:
                self.root.clipboard_clear()
        except tk.TclError:
            pass
        self._clipboard_snapshot = ""

    def _invalidate_ai_preview(self) -> None:
        if self.ai_prepared is not None:
            self.ai_prepared = None
            self.ai_preview_status_var.set("輸入或病人已變更；必須重新建立預覽")

    def _invalidate_emergency_preview(self) -> None:
        if self.emergency_prepared is not None:
            self.emergency_prepared = None
            self.emergency_preview_status_var.set("輸入或病人已變更；必須重新建立預覽")

    def _cloud_allowed(self) -> bool:
        if not self.external_ai_var.get() or not self.policy_ack_var.get():
            messagebox.showerror(
                "外部 AI 未啟用",
                "請到「隱私與模型」同時啟用外部 AI，並確認院內政策／資料使用權限。",
            )
            return False
        if not self.zdr_var.get() and not messagebox.askyesno(
            "ZDR 已關閉",
            "目前沒有強制 Zero Data Retention endpoint。這會增加資料留存風險，仍要繼續嗎？",
        ):
            return False
        return True

    def _save_privacy_settings(self) -> None:
        self.settings.external_ai_enabled = self.external_ai_var.get()
        self.settings.privacy_acknowledged = self.policy_ack_var.get()
        self.settings.require_zdr = self.zdr_var.get()
        self.settings.save()

    def _connect_openrouter(self) -> None:
        if not messagebox.askyesno(
            "OpenRouter 瀏覽器登入",
            "將開啟 OpenRouter 官方登入頁。授權完成後 WardLens 會建立／取得專用 key、驗證，並存入 Windows Credential Manager；不必複製或手打。日後可在 OpenRouter 帳戶撤銷該 key。繼續？",
        ):
            return

        def task() -> str:
            key = self.oauth.connect()
            return self._verify_and_store_api_key(key)

        self._run_async("等待 OpenRouter 瀏覽器授權…", task, self._api_key_saved)

    def _paste_api_key_from_clipboard(self) -> None:
        try:
            key = self.root.clipboard_get().strip()
        except tk.TclError:
            messagebox.showerror("剪貼簿沒有 key", "請先在 OpenRouter 複製 API key。")
            return
        if not key.startswith("sk-or-") or len(key) < 30:
            messagebox.showerror("剪貼簿沒有 key", "剪貼簿內容不像 OpenRouter API key。")
            return
        if not messagebox.askyesno(
            "從剪貼簿匯入",
            "將驗證剪貼簿中的 OpenRouter key，存入 Windows Credential Manager，成功後立即清除剪貼簿。繼續？",
        ):
            return
        try:
            if self.root.clipboard_get().strip() == key:
                self.root.clipboard_clear()
        except tk.TclError:
            pass

        def task() -> str:
            return self._verify_and_store_api_key(key)

        def success(value: str) -> None:
            self._api_key_saved(value)

        self._run_async("正在驗證剪貼簿中的 OpenRouter key…", task, success)

    def _set_api_key(self) -> None:
        key = simpledialog.askstring(
            "OpenRouter API key",
            "貼上 key（不會顯示；驗證成功後存入 Windows Credential Manager）：",
            show="•",
            parent=self.root,
        )
        if not key:
            return
        key = key.strip()

        self._run_async(
            "正在驗證 OpenRouter API key…",
            lambda: self._verify_and_store_api_key(key),
            self._api_key_saved,
        )

    def _verify_and_store_api_key(self, key: str) -> str:
        value = key.strip()
        self.ai.client.verify_key(value)
        self.secret_store.set("openrouter_api_key", value)
        return value

    def _api_key_saved(self, value: str) -> None:
        self._session_api_key = value
        self.key_status_var.set("API key：已驗證並存入 Windows Credential Manager")
        messagebox.showinfo("API key", "設定完成；之後不必再次輸入長 key。")

    def _delete_api_key(self) -> None:
        if not messagebox.askyesno(
            "移除本機 API key",
            "確定從作業系統憑證庫移除 WardLens 的 OpenRouter key？這不會撤銷 OpenRouter 帳戶中的 key；若不再使用，請另至 OpenRouter key 管理頁撤銷。",
        ):
            return
        try:
            self.secret_store.delete("openrouter_api_key")
            self._session_api_key = ""
        except Exception as exc:
            self._show_error(exc)
            return
        self.key_status_var.set("API key：未設定")
        messagebox.showinfo("API key", "已刪除。")

    def _get_api_key(self) -> str:
        if self._session_api_key:
            return self._session_api_key
        try:
            self._session_api_key = self.secret_store.get("openrouter_api_key") or ""
        except SecretStoreError as exc:
            self._show_error(exc)
            return ""
        self.key_status_var.set(
            "API key：已存於作業系統憑證庫" if self._session_api_key else "API key：未設定"
        )
        return self._session_api_key

    def _toggle_developer_mode(self) -> None:
        enabled = self.developer_mode_var.get()
        if enabled and not messagebox.askyesno(
            "啟用開發者模式",
            "自訂模型與 prompt 會改變臨床草稿行為。變更後必須先用合成資料測試，且仍須逐次閱讀 outbound 預覽。啟用？",
        ):
            self.developer_mode_var.set(False)
            enabled = False
        self.settings.developer_mode = enabled
        self.settings.save()
        self._apply_developer_state()

    def _apply_developer_state(self) -> None:
        enabled = self.developer_mode_var.get()
        self.developer_button.configure(state=tk.NORMAL if enabled else tk.DISABLED)
        overrides = len(self.settings.custom_profiles) + len(self.settings.custom_prompts)
        self.developer_status_var.set(
            f"已套用 {overrides} 項自訂值" if overrides else "目前使用內建值"
        )

    def _open_developer_settings(self) -> None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成後再調整設定。")
            return
        if not self.developer_mode_var.get():
            messagebox.showerror("開發者模式未啟用", "請先勾選啟用開發者模式。")
            return
        self._developer_dialog = DeveloperSettingsDialog(
            self.root,
            settings=self.settings,
            client=self.ai.client,
            on_saved=self._developer_settings_saved,
        )

    def _developer_settings_saved(self) -> None:
        self.ai.builder = PromptBuilder(overrides=self.settings.custom_prompts)
        self.ai_prepared = None
        self.emergency_prepared = None
        self.ai_preview_status_var.set("開發者設定已變更；必須重新建立預覽")
        self.emergency_preview_status_var.set("開發者設定已變更；必須重新建立預覽")
        self._refresh_model_summary()
        self._apply_developer_state()

    def _refresh_model_summary(self) -> None:
        rows = []
        for key, default in DEFAULT_PROFILES.items():
            profile = self.settings.profile(key)
            marker = " *custom" if key in self.settings.custom_profiles else ""
            rows.append(
                f"{key:16}  {profile.model:31}  reasoning={profile.reasoning_effort:6}  "
                f"tokens={profile.max_tokens if profile.max_tokens is not None else '供應商預設'}{marker}  {default.intended_use}"
            )
        self._replace_text(self.model_box, "\n".join(rows))

    def _cancel_generation(self) -> None:
        self._cancel_event.set()
        self.ai.client.cancel()
        self.status_var.set("正在停止生成…")

    def _emergency_profile_changed(self) -> None:
        key = self.emergency_profile_var.get()
        if key in DEEP_PROFILES:
            self.emergency_mode_warning_var.set(
                "此為較慢的第二輪複核；急症第一輪請先用 emergency_fast，且不要等待 AI 才叫支援。"
            )
        else:
            self.emergency_mode_warning_var.set("急症第一輪仍須同步處置與叫支援，不要等待模型。")

    def _check_ai_connection(self) -> None:
        key = self._get_api_key()
        if not key:
            messagebox.showinfo("尚未連線", "請先用瀏覽器登入 OpenRouter，或貼上一次 key。")
            return
        profiles = [self.settings.profile(name) for name in DEFAULT_PROFILES]
        require_zdr = self.zdr_var.get()
        self._run_async(
            "檢查 OpenRouter key 與模型目錄；不傳送病歷…",
            lambda: self.ai.client.check_connection(key, profiles, require_zdr=require_zdr),
            lambda report: messagebox.showinfo("OpenRouter 連線檢查", report),
        )

    def _handle_stream_error(self, exc: Exception, output: ScrolledText) -> None:
        self._append_text(output, "\n\n【生成中斷：以上內容不完整，不可依此執行完整處置】")
        self._show_error(exc)

    def _run_async(
        self,
        label: str,
        task: Callable[[], Any],
        success: Callable[[Any], None],
        *,
        phase: str = "operation",
    ) -> None:
        if self._busy:
            messagebox.showwarning("工作進行中", "請等待目前工作完成或先停止生成。")
            return
        self._busy = True
        self.status_var.set(label)
        # Keep the consented draft unchanged until refresh succeeds or fails.
        self.ai_workspace.set_busy(True)
        self.emergency_workspace.set_busy(True)

        def worker() -> None:
            try:
                result = task()
            except Exception as exc:
                self.root.after(0, lambda error=exc: self._show_error(error, phase=phase))
            else:
                self.root.after(
                    0, lambda value=result: self._finish_success(success, value, phase=phase)
                )
            finally:
                self.root.after(0, self._mark_idle)

        threading.Thread(target=worker, daemon=True, name="wardlens-task").start()

    def _finish_success(
        self, callback: Callable[[Any], None], value: Any, *, phase: str = "operation"
    ) -> None:
        try:
            callback(value)
        except Exception as exc:
            self._show_error(exc, phase=phase)

    def _mark_idle(self) -> None:
        self._busy = False
        self.ai_workspace.set_busy(False)
        self.emergency_workspace.set_busy(False)

    def _show_error(self, exc: Exception, *, phase: str = "operation") -> None:
        if isinstance(exc, DataLeakRisk):
            title = "去識別檢查未通過"
            detail = str(exc)
        elif isinstance(exc, (EMRError, OpenRouterError, SecretStoreError, ValueError)):
            title = "無法完成"
            detail = str(exc)
        else:
            title = "未預期錯誤"
            detail = operation_error_detail(exc, phase=phase)
        self.status_var.set(detail)
        messagebox.showerror(title, detail)

    @staticmethod
    def _replace_text(widget: ScrolledText, value: str) -> None:
        old_state = str(widget.cget("state"))
        if old_state == tk.DISABLED:
            widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", value)
        if old_state == tk.DISABLED:
            widget.configure(state=tk.DISABLED)

    @staticmethod
    def _append_text(widget: ScrolledText, value: str) -> None:
        widget.insert(tk.END, value)
        widget.see(tk.END)

    def _on_close(self) -> None:
        self._cancel_event.set()
        self.ai.client.cancel()
        self._clear_clipboard_if_unchanged()
        try:
            self.adapter.logout()
        except Exception:
            pass
        self._clear_clinical_state()
        self._session_api_key = ""
        self.root.destroy()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WardLens portable rounding assistant")
    parser.add_argument("--demo", action="store_true", help="start with synthetic demo data")
    parser.add_argument("--version", action="version", version=f"WardLens {__version__}")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    root = tk.Tk()
    install_tk_exception_handler(root)
    WardLensApp(root, force_demo=args.demo)
    root.mainloop()
