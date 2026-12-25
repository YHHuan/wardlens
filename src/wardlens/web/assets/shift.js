/* Standalone shift tab. Only the opaque patient ID selected from the current
 * roster crosses the API boundary; free text is never parsed for identity. */
(function () {
  "use strict";

  const statuses = {
    queued: "等候中", running: "讀取中", complete: "已整理",
    partial: "部分缺漏", blocked: "需核對", cancelled: "已取消",
  };
  const pending = job => ["queued", "running"].includes(job.status);
  const clean = value => String(value || "").normalize("NFKC").trim().toUpperCase();
  const numberKey = text => clean(text).replace(/^0+(?=\d+$)/, "");
  const location = patient => [patient.ward, patient.bed].filter(Boolean).join("-") || patient.location || "床位未辨識";
  const identity = patient => [
    patient.name || "姓名未提供",
    patient.histno ? "病歷末 " + patient.histno.slice(-4) : "病歷號未提供",
    patient.case_no ? "住院末 " + patient.case_no.slice(-4) : "清單未列住院序號",
  ].join(" · ");

  // A bare numeric bed is usable only if unique within the selected scope.
  // Do not pick the first match for duplicate admissions or ward collisions.
  function matchBeds(patients, ward, typed) {
    const tokens = clean(typed).split(/[\s,、;]+/).filter(Boolean);
    if (!tokens.length) return { ids: [] };
    if (tokens.length > 3) return { error: "每次最多選 3 床。" };
    const ids = new Set();
    for (const token of tokens) {
      const matches = patients.filter(patient => {
        if (!patient.bed || !patient.ward || (ward && patient.ward !== ward)) return false;
        const prefix = clean(patient.ward);
        const bed = numberKey(patient.bed);
        return numberKey(token) === bed ||
          ["-", "+", "/"].some(separator => token.startsWith(prefix + separator) &&
            numberKey(token.slice(prefix.length + 1)) === bed);
      });
      if (!matches.length) return { error: "這個病房或床號不在目前名單中。請核對病房，或直接選床。" };
      if (matches.length > 1) return { error: "有同號病床或多次住院。請按「選床」核對病房、病人與住院序號。" };
      ids.add(matches[0].id);
    }
    return { ids: [...ids] };
  }

  function node(tag, text, className) {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    if (className) item.className = className;
    return item;
  }
  function button(label, handler, className, id) {
    const item = node("button", label, className);
    item.type = "button";
    if (id) item.id = id;
    item.addEventListener("click", handler);
    return item;
  }
  function input(label, placeholder, max) {
    const field = node("input");
    field.autocomplete = "off";
    field.spellcheck = false;
    field.setAttribute("aria-label", label);
    field.placeholder = placeholder;
    field.maxLength = max;
    return field;
  }
  function svg(parent, tag, attrs) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    parent.append(element);
    return element;
  }

  function landscape(parent) {
    const art = svg(parent, "svg", {viewBox: "0 0 360 106", class: "sh-hills", "aria-hidden": "true"});
    svg(art, "circle", {cx: 235, cy: 54, r: 36, fill: "#f6d59b"});
    for (const [fill, d] of [
      ["#e1f1e9", "M0 105Q75 54 140 60T275 68Q310 54 360 59V106H0"],
      ["#c7e4da", "M0 105Q60 85 113 73T206 86Q265 45 360 40V106H0"],
      ["#8ac8ba", "M0 106Q89 63 192 91T360 65V106H0"],
      ["#53a597", "M0 106Q67 95 144 103T294 84L360 78V106"],
    ]) svg(art, "path", {fill, d});
    svg(art, "path", {d: "M95 35q7-2 13 5 2-8 11-10m11-11q5-1 10 4 3-6 8-7m6 29q4-2 9 2 2-6 8-7",
      stroke: "#477d76", fill: "none", "stroke-width": 2, "stroke-linecap": "round"});
  }

  const formattedTime = new Intl.DateTimeFormat("zh-TW", {
    timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  function clock(stamp) {
    if (!stamp) return "時間未明";
    // A date with no time is not a measurement taken at midnight.
    if (!/[T ]\d\d:\d\d.*(?:Z|[+-]\d\d:\d\d)$/.test(stamp)) return stamp;
    const d = new Date(stamp);
    return Number.isNaN(d.valueOf()) ? stamp : formattedTime.format(d);
  }

  let app = null;
  function newBoard(root) {
    const board = {root, cards: new Map(), chosen: [], roster: [], jobs: []};
    board.indicator = node("span", "", "sh-indicator");
    board.indicator.hidden = true;
    document.querySelector('[data-tab="shift"]')?.append(board.indicator);
    const banner = node("div", null, "sh-hero");
    board.kicker = node("p", "", "sh-kicker");
    board.title = node("h1");
    banner.append(board.kicker, board.title);
    landscape(banner);
    const composer = node("section", null, "sh-composer");
    board.welcome = node("div", null, "sh-welcome");
    board.panel = node("div");
    const entry = node("div", null, "sh-entry");
    const ward = board.ward = node("select");
    ward.id = "shift-ward";
    ward.setAttribute("aria-label", "從名單選擇病房");
    const beds = board.beds = input("病床號，最多三床", "病床號，例如 01 02 03", 100);
    beds.id = "shift-beds";
    const pick = button("選床", () => choose(board, false), "sh-tint", "shift-pick");
    const urgent = button("急查一床", () => choose(board, true), "sh-urgent", "shift-urgent");
    entry.append(ward, beds, pick, urgent);
    board.selected = node("div", null, "sh-selected");
    board.selected.setAttribute("aria-live", "polite");
    board.hint = node("p", null, "sh-info");
    board.start = button("整理近期資料", () => enqueue(board, board.chosen), "primary", "shift-start");
    const tools = node("div", null, "sh-tools");
    board.cache = button("查看 24h 暫存", () => enqueue(board, board.chosen, false, false, true), "quiet", "shift-cache");
    tools.append(board.hint, button("多人查房單",()=>board.bridge.tab("sheet"),"quiet","shift-sheet"),board.cache,board.start);
    board.panel.append(entry, board.selected, tools);
    board.message = node("p", "", "sh-error");
    board.message.setAttribute("role", "alert");
    board.message.hidden = true;
    composer.append(board.welcome, board.panel, board.message);

    const progress = node("div", null, "sh-progress");
    progress.append(node("h2", "本班進度"));
    board.count = node("span", "", "sh-info");
    board.count.setAttribute("role", "status");
    progress.append(board.count);
    board.alerts = node("div", null, "sh-due-list");
    board.feed = node("div", null, "sh-feed");
    board.list = node("section");
    board.list.append(progress, board.alerts, board.feed);
    board.footer = node("p", "單次快照，不會自動追蹤新結果。未完成待辦會列入查房單。閒置約一小時會結束並清除待辦。", "sh-footer");
    root.append(banner, composer, board.list, board.footer);

    function update() {
      const result = matchBeds(board.roster, ward.value, beds.value);
      board.chosen = result.ids || [];
      message(board, result.error);
      renderSelection(board);
    }
    beds.addEventListener("input", e => { if (!e.isComposing) update(); });
    beds.addEventListener("compositionend", update);
    ward.addEventListener("change", update);
    beds.addEventListener("keydown", e => {
      if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      update();
      if (!board.chosen.length) choose(board, false);
      else board.start.focus();
    });
    return board;
  }

  function message(board, text) {
    board.message.textContent = text || "";
    board.message.hidden = !text;
  }
  function renderSelection(board) {
    board.selected.replaceChildren();
    for (const id of board.chosen) {
      const p = board.roster.find(patient => patient.id === id);
      const chip = button("", () => {
        board.chosen = board.chosen.filter(other => other !== id);
        board.beds.value = "";
        message(board);
        renderSelection(board);
      }, "sh-chip");
      chip.setAttribute("aria-label", "移除 " + location(p) + " " + identity(p));
      chip.append(node("b", location(p)), node("span", identity(p)), node("span", "×"));
      board.selected.append(chip);
    }
    board.hint.textContent = board.chosen.length
      ? "核對病房、床號與住院身分後送出"
      : "最多 3 床 · 可輸入病房-床號，或直接選床";
    board.start.textContent = board.chosen.length ? "整理這 " + board.chosen.length + " 床" : "整理近期資料";
    board.cache.disabled = board.start.disabled = Boolean(board.sending || !board.chosen.length);
  }

  // Keep the picker independent of the main selection, in particular when an
  // urgent look-up interrupts a batch that has not yet been submitted.
  function choose(board, urgent) {
    const dialog = board.dialog = node("dialog", null, "sh-dialog");
    const title = urgent ? "急查一床" : "選擇床位";
    dialog.setAttribute("aria-label", title);
    const head = node("div", null, "sh-tools");
    head.append(node("h2", title), button("關閉", () => dialog.close(), "quiet"));
    const help = urgent
      ? "急查會停止單床長期載入，保留已讀部分。若有立即危險，先依院內流程叫支援。急查只整理近期重點，請核對資料時間。"
      : "請核對病房、床號、病歷末碼與住院序號。";
    const filter = input("搜尋本次名單", "搜尋病房、床號、姓名或病歷號", 100);
    const choices = node("div", null, "sh-choices");
    const selected = new Set(urgent ? [] : board.chosen);
    const note = node("p", "", "sh-error");
    note.setAttribute("role", "alert");
    const accept = button("", () => {
      dialog.close();
      if (urgent) {
        enqueue(board, [...selected], true, true);
      } else {
        board.chosen = [...selected];
        board.beds.value = "";
        board.ward.value = "";
        message(board);
        renderSelection(board);
        board.start.focus();
      }
    }, "primary", "shift-apply");
    const preview = node("div", null, "sh-pick-summary");
    const bar = node("div", null, "sh-tools");
    bar.append(button("清除選取", () => {selected.clear(); update();}, "quiet"), accept);
    dialog.append(head, node("p", help, urgent ? "sh-safety" : "sh-info"), filter, choices, note, preview, bar);
    const options = [];
    for (const p of board.roster) {
      const item = button("", () => {
        if (selected.has(p.id)) selected.delete(p.id);
        else {
          if (urgent) selected.clear();
          if (selected.size >= 3) { note.textContent = "已選 3 床，請先取消一床。"; return; }
          selected.add(p.id);
        }
        update();
      }, "sh-choice");
      item.append(node("b", location(p)), node("span", identity(p)));
      choices.append(item);
      options.push([p, item]);
    }
    const none = node("p", "名單中沒有符合的病人，請確認病房和床號。", "sh-info");
    choices.append(none);
    function update() {
      note.textContent = "";
      let visible = 0;
      preview.replaceChildren();
      for (const [p, item] of options) {
        item.hidden = !clean([location(p), p.name, p.histno].join(" ")).includes(clean(filter.value));
        if (!item.hidden) visible++;
        item.setAttribute("aria-pressed", selected.has(p.id) ? "true" : "false");
        if (selected.has(p.id)) preview.append(node("div", location(p) + "　" + identity(p)));
      }
      none.hidden = visible !== 0;
      accept.textContent = urgent ? "優先讀取" : "套用 " + selected.size + " 床";
      accept.disabled = urgent && !selected.size;
    }
    filter.addEventListener("input", update);
    dialog.addEventListener("close", () => {
      if (board.dialog === dialog) board.dialog = null;
      dialog.remove();
    }, {once: true});
    update();
    board.root.append(dialog);
    dialog.showModal();
    filter.focus();
  }


  async function enqueue(board, ids, urgent = false, refresh = false, history = false) {
    if (board.sending || !ids.length) return;
    const fromComposer = ids === board.chosen;
    const submitted = board.chosen;
    board.sending = true;
    renderSelection(board);
    try {
      message(board);
      await board.bridge.run("shift_enqueue", {
        epoch: board.epoch, patient_ids: ids, urgent, refresh, history,
      });
      if (board !== app) return;
      if (fromComposer && board.chosen === submitted) {
        board.chosen = [];
        board.beds.value = "";
      }
    } catch (error) {
      if (board === app) message(board, error.message || "未能排入，請核對本班名單。");
    } finally {
      board.sending = false;
      if (board === app) renderSelection(board);
    }
  }

  function cardShell(board, job) {
    const card = {id: job.id, root: node("article", null, "sh-card")};
    card.main = node("div");
    card.todos = node("div", null, "sh-todos");
    card.error = node("p", "", "sh-error");
    card.error.setAttribute("role", "alert");
    card.root.tabIndex = -1;
    card.request = async (name, fields = {}) => {
      if (card.inFlight || board !== app || !card.root.isConnected) return false;
      card.error.textContent = "";
      card.inFlight = true;
      try {
        await board.bridge.run(name, {id: card.id, ...fields});
        return board === app && card.root.isConnected;
      } catch (error) {
        card.error.textContent = error.message || "操作未完成，請重試。";
        return false;
      } finally {card.inFlight = false;}
    };
    const task = node("details", null, "sh-task");
    task.append(node("summary", "＋ 新增待辦"));
    const form = node("form", null, "sh-task-form");
    const text = input("待辦內容", "要回來追什麼？", 150);
    text.required = true;
    const minutes = node("select");
    minutes.setAttribute("aria-label", "提醒時間");
    for (const n of [0, 5, 15, 30, 60, 120, 240, 480, 720, 1440]) {
      minutes.add(new Option(!n ? "不提醒" : (n < 60 ? n + " 分鐘後" : (n / 60) + " 小時後"), String(n)));
    }
    const add = node("button", "加入", "primary");
    add.type = "submit";
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (!text.value.trim() || add.disabled) return;
      add.disabled = true;
      const original = text.value;
      try {
        if (await card.request("shift_todo", {text: original.trim(), minutes: Number(minutes.value)}) &&
            text.value === original) {
          text.value = "";
          task.open = false;
        }
      } finally {add.disabled = false;}
    });
    form.append(text, minutes, add);
    task.append(form);
    card.task = task;
    card.root.append(card.main, card.todos, task, card.error);
    return card;
  }

  function drawSummary(card, board, job, p) {
    const data = job.summary || {};
    const top = node("div", null, "sh-card-top");
    top.append(node("h3", location(p)), node("span", identity(p), "sh-patient"));
    if (job.urgent) top.append(node("span", "急查", "sh-safety"));
    top.append(node("span", statuses[job.status] || "未確認", "sh-badge"));
    const time = node("span", data.time ? "擷取 " + clock(data.time) : "", "sh-stamp");
    top.append(time);
    const showing = job.status !== "blocked" && Boolean(data.time);
    const content = [top];
    if (showing) {
      const scope = data.historical ? "24h 歷史暫存 · 未重新讀取，請先更新" :
        (data.cached ? "沿用本班快照 · " : "") +
        (job.urgent ? "急查範圍 · 生命徵象、基本檢驗與用藥" : "近 1 個月檢驗重點 · 近 3 日報告重點");
      content.push(node("p", scope, data.historical ? "sh-alert" : "sh-info"));
    }
    if (pending(job)) content.push(node("p", job.status === "queued" ? "等候前一床讀取完成。" : "正在核對與讀取近期資料…", "sh-busy"));
    if (job.status === "cancelled") content.push(node("p", "本次擷取已停止，資料可能不完整。", "sh-alert"));
    if (data.notices?.length) {
      const notes=node("details",null,"sh-info");
      notes.append(node("summary","查詢範圍與提醒"));
      for (const text of data.notices) notes.append(node("p",text));
      content.push(notes);
    }
    if (job.status === "partial" && !(data.warnings || []).length) content.push(node("p", "部分資料未取得，請核對原始紀錄。", "sh-alert"));
    if (showing) {
      const rows = node("div", null, "sh-metrics");
      for (const metric of data.metrics || []) {
        const group = node("div", null, "sh-measure");
        group.append(node("b", metric.label), node("strong", metric.value || metric.value === 0 ? metric.value : "未取得"));
        if (metric.unit && !String(metric.value).endsWith(metric.unit)) group.append(node("small", metric.unit));
        const spark=board.bridge.miniTrend?.(metric);
        if (spark) {
          group.append(spark);
          group.append(node("div",metric.history.map(p=>p.value).join(" → "),"sh-measure-history"));
        }
        if (metric.note) group.append(node("div",metric.note,"warning"));
        group.append(node("div", metric.time || "時間未明", "sh-measure-time"));
        rows.append(group);
      }
      if (rows.childElementCount) content.push(rows);
      else content.push(node("p", "尚未取得可顯示的量測數值。", "sh-alert"));
      for (const [title, lines] of [["摘要", data.notes], ["報告", data.reports], ["處置", data.procedures]]) {
        if (!lines || !lines.length) continue;
        const row = node("div", null, "sh-detail");
        const values = node("div");
        for (const line of lines) values.append(node("div", line));
        row.append(node("b", title), values);
        content.push(row);
      }
      if (!job.urgent && !data.reports?.length) content.push(node("p", "沒有可顯示的報告，請核對索引與原始結果。", "sh-info"));
    }
    if (data.warnings?.length) {
      const warning = node("div", null, "sh-alert");
      warning.append(node("p", data.warnings[0]));
      if (data.warnings.length > 1) {
        const details = node("details");
        details.append(node("summary", "其他提醒 " + (data.warnings.length - 1) + " 項"));
        for (const text of data.warnings.slice(1)) details.append(node("p", text));
        warning.append(details);
      }
      content.push(warning);
    }
    const buttons = node("div", null, "sh-actions");
    if (pending(job)) {
      buttons.append(button("取消此床", () => card.request("shift_cancel"), "quiet danger-text"));
    } else {
      if (showing && !data.historical && job.status !== "cancelled") {
        buttons.append(button("開啟查房", async () => {
          if (await card.request("shift_open")) board.bridge.tab("rounding");
        }, "sh-tint"));
        buttons.append(button("急症處置", async () => {
          if (await card.request("shift_open")) board.bridge.tab("emergency");
        }, "quiet"));
      }
      if (job.status !== "blocked" || !data.reason || ["timeout","network","other"].includes(data.reason)) {
        buttons.append(button("重新讀取", () => enqueue(board, [p.id], job.urgent, true), "quiet"));
      }
      if (["blocked","partial"].includes(job.status)) {
        buttons.append(button("查看診斷", () => {
          board.bridge.tab("browser");
          document.getElementById("field-run").click();
        }, "quiet"));
      }
    }
    content.push(buttons);
    card.root.dataset.status = job.status;
    card.main.replaceChildren(...content);
    card.task.hidden = job.status === "blocked";
  }

  const due = todo => !todo.done && todo.due && Date.parse(todo.due) <= Date.now();
  function renderCards(board) {
    const byId = new Map(board.roster.map(p => [p.id, p]));
    const jobs = board.jobs.filter(job => byId.has(job.patient_id));
    const keep = new Set(jobs.map(job => job.id));
    for (const [id, card] of board.cards) {
      if (!keep.has(id)) {card.root.remove(); board.cards.delete(id);}
    }
    board.list.hidden = !jobs.length;
    const working = jobs.filter(pending).length;
    const gaps = jobs.filter(job => ["blocked", "partial", "cancelled"].includes(job.status)).length;
    const dueItems = [];
    jobs.forEach((job, index) => {
      const p = byId.get(job.patient_id);
      let card = board.cards.get(job.id);
      if (!card) {
        card = cardShell(board, job);
        board.cards.set(job.id, card);
      }
      if (board.feed.children[index] !== card.root) board.feed.insertBefore(card.root, board.feed.children[index] || null);
      const signature = JSON.stringify([p.case_no, job.status, job.urgent, job.summary]);
      if (card.signature !== signature) {
        drawSummary(card, board, job, p);
        card.signature = signature;
      }
      const todos = job.status === "blocked" ? [] : (job.todos || []);
      const todoSignature = JSON.stringify([todos, todos.map(due)]);
      if (card.todoSignature !== todoSignature) {
        card.todos.replaceChildren();
        for (const todo of todos) {
          const item = node("div", null, "sh-todo" + (due(todo) ? " sh-overdue" : ""));
          item.append(node("span", todo.text, todo.done ? "sh-done" : ""));
          if (todo.due) item.append(node("small", (due(todo) ? "已到時 · " : "") + clock(todo.due)));
          item.append(todo.done ? node("span", "已完成", "sh-info") :
            button("完成", () => card.request("shift_done", {todo_id: todo.id}), "sh-tint"));
          card.todos.append(item);
        }
        card.todoSignature = todoSignature;
      }
      for (const todo of todos.filter(due)) dueItems.push({p, todo, card});
    });
    const counts = [
      board.working || working ? "進行中 " + working : "",
      "已整理 " + jobs.filter(job => job.status === "complete").length,
      gaps ? "需查看 " + gaps : "",
      dueItems.length ? "待辦到時 " + dueItems.length : "",
    ].filter(Boolean).join("　·　");
    if (board.count.textContent !== counts) board.count.textContent = counts;
    board.indicator.hidden = !dueItems.length;
    board.indicator.textContent = dueItems.length ? "到時 " + dueItems.length : "";
    const alertKey = JSON.stringify(dueItems.map(({card, todo}) => [card.id, todo]));
    if (alertKey !== board.alertKey) {
      board.alertKey = alertKey;
      board.alerts.replaceChildren();
      for (const {p, todo, card} of dueItems) {
        board.alerts.append(button(location(p) + " · " + todo.text, () => {
          card.root.focus(); card.root.scrollIntoView({block: "center"});
        }, "sh-overdue"));
      }
    }
  }

  window.clearShift = function () {
    if (!app) return;
    if (app.dialog) app.dialog.close();
    app.indicator.remove();
    app.root.replaceChildren();
    app = null;
  };

  window.renderShift = function (state, bridge) {
    const root = document.getElementById("shiftRoot");
    if (!root) return;
    const roster = state.patients || [];
    const signature = JSON.stringify([state.logged_in, state.demo,
      roster.map(p => [p.id, p.ward, p.bed, p.histno, p.name, p.case_no])]);
    if (app && app.signature !== signature) {
      // Background verification may fill a blank encounter while the user is
      // typing a follow-up. Preserve the form only for that exact transition.
      const resolved = JSON.stringify([state.logged_in, state.demo,
        app.roster.map((p,i) => [p.id, p.ward, p.bed, p.histno, p.name, p.case_no || roster[i]?.case_no])]);
      if (resolved !== signature) window.clearShift();
      else {
        app.signature = signature;
        app.roster = roster;
        renderSelection(app);
      }
    }
    if (!app) {
      app = newBoard(root);
      app.signature = signature;
      app.roster = roster;
      const ready = Boolean(roster.length);
      app.welcome.hidden = ready;
      app.panel.hidden = !ready;
      app.footer.hidden = !ready;
      app.kicker.textContent = (state.demo ? "合成示範" : "本機整理") + (ready ? "　·　名單 " + roster.length + " 人" : "");
      app.title.textContent = ready ? "想先看哪一床？" : "開始這一班";
      if (ready) {
        const wards = [...new Set(roster.map(p => p.ward).filter(Boolean))];
        app.ward.add(new Option("全部病房", ""));
        for (const ward of wards) app.ward.add(new Option(ward, ward));
        if (wards.length === 1) app.ward.value = wards[0];
        renderSelection(app);
      } else {
        const isLoggedIn = state.logged_in;
        const prompt = isLoggedIn ? "以醫師燈號或病房載入清單，再選擇要整理的床位。" :
          "登入並載入名單後，可一次整理三床。使用本機摘要不需要 AI 帳號。";
        const jump = button(isLoggedIn ? "前往病人清單" : "前往登入", () => {
          if (!isLoggedIn) document.getElementById("login-panel").open = true;
          const target = document.getElementById(isLoggedIn ? "search-by" : "login-button");
          target.scrollIntoView({block: "nearest"}); target.focus();
        }, "primary");
        app.welcome.append(node("p", prompt), jump);
      }
    }
    app.epoch = state.epoch;
    app.bridge = bridge;
    app.jobs = state.shift?.jobs || [];
    app.working = Boolean(state.shift?.working);
    app.cache.hidden = state.demo || !state.settings?.shift_cache;
    renderCards(app);
  };
})();
