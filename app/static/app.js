/* 录音档案网页前端：原生 JS，无依赖。 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------ 工具
  function fmtBytes(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    if (n < 1024) return n + " B";
    const units = ["KiB", "MiB", "GiB"];
    let v = n / 1024;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i += 1;
    }
    return v.toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2) + " " + units[i];
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined) return "—";
    const s = Math.round(sec);
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m + ":" + String(r).padStart(2, "0");
  }

  function shortSha(h) {
    return h ? h.slice(0, 16) + " … " + h.slice(-12) : "—";
  }

  function showStatus(el, kind, html) {
    el.hidden = false;
    el.className = "status " + kind;
    el.innerHTML = html;
  }

  function clearStatus(el) {
    el.hidden = true;
    el.innerHTML = "";
    el.className = "status";
  }

  function errorHtml(code, message, extra) {
    return (
      (code ? '<span class="status-code">' + escapeHtml(code) + "</span>" : "") +
      "<strong>无法完成：</strong>" + escapeHtml(message) +
      (extra ? '<div style="margin-top:6px">' + escapeHtml(extra) + "</div>" : "")
    );
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function filenameFromDisposition(cd, fallback) {
    if (!cd) return fallback;
    let m = /filename\*=UTF-8''([^;]+)/i.exec(cd);
    if (m) {
      try { return decodeURIComponent(m[1].trim()); } catch (_) { /* ignore */ }
    }
    m = /filename="([^"]+)"/i.exec(cd);
    if (m) return m[1];
    return fallback;
  }

  function setBusy(btn, busy, busyText) {
    btn.disabled = busy;
    if (busy) {
      btn.dataset.originalText = btn.innerHTML;
      btn.innerHTML = '<span class="spinner"></span>' + escapeHtml(busyText || "处理中…");
    } else if (btn.dataset.originalText) {
      btn.innerHTML = btn.dataset.originalText;
    }
  }

  // ------------------------------------------------------------ 选项卡
  const tabs = document.querySelectorAll(".tab-btn");
  const panels = document.querySelectorAll(".panel");
  function switchTab(name) {
    tabs.forEach((t) => {
      const active = t.dataset.tab === name;
      t.classList.toggle("active", active);
      t.setAttribute("aria-selected", active ? "true" : "false");
    });
    panels.forEach((p) => {
      p.hidden = p.id !== "panel-" + name;
    });
    if (location.hash !== "#" + name) {
      history.replaceState(null, "", "#" + name);
    }
  }
  tabs.forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));
  if (["#split", "#restore", "#samples"].includes(location.hash)) {
    switchTab(location.hash.slice(1));
  }

  // ------------------------------------------------------------ 文件选择提示 + 拖拽
  function bindFileInput(inputId, hintId, defaultHint) {
    const input = $(inputId);
    const hint = $(hintId);
    input.addEventListener("change", () => {
      const f = input.files && input.files[0];
      hint.textContent = f ? f.name + "（" + fmtBytes(f.size) + "）" : defaultHint;
    });
    const zone = input.closest(".dropzone");
    if (zone) {
      ["dragenter", "dragover"].forEach((ev) =>
        zone.addEventListener(ev, (e) => {
          e.preventDefault();
          zone.classList.add("dragover");
        })
      );
      ["dragleave", "drop"].forEach((ev) =>
        zone.addEventListener(ev, (e) => {
          e.preventDefault();
          zone.classList.remove("dragover");
        })
      );
      zone.addEventListener("drop", (e) => {
        const dt = e.dataTransfer;
        if (dt && dt.files && dt.files.length) {
          input.files = dt.files;
          input.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });
    }
    return input;
  }

  const wavInput = bindFileInput("wavInput", "wavFileHint", "未选择文件 · 单个文件最大 512 MiB（128 MiB 采样可流式处理）");
  const previewInput = bindFileInput("previewInput", "previewHint", "仅含 fmt + data 的那份");
  const archiveInput = bindFileInput("archiveInput", "archiveHint", ".rarc（RARC1 容器，无采样）");

  // ------------------------------------------------------------ 拆分
  const splitForm = $("splitForm");
  const splitStatus = $("splitStatus");
  const splitResult = $("splitResult");
  const splitSubmit = $("splitSubmit");

  function renderSplitResult(job) {
    const f = job.format || {};
    const notes = (job.chunks || []).filter((c) => c.is_notes);
    const chips = (job.chunks || [])
      .map((c) => '<span class="chip' + (c.is_notes ? " notes" : "") + '">' +
        escapeHtml(c.id) + " · " + fmtBytes(c.size) + "</span>")
      .join("");
    $("splitMeta").innerHTML = [
      ["原始文件", escapeHtml(job.original_filename || "—")],
      ["原始大小", fmtBytes(job.source && job.source.size)],
      ["采样格式", (f.sample_rate || "?") + " Hz · " + (f.bits_per_sample || "?") + " bit · " + (f.channels || "?") + " 声道"],
      ["时长", fmtDuration(job.duration_seconds)],
      ["data 采样", fmtBytes(job.data_size)],
      ["备注块", job.notes_chunk_count + " 个（" + notes.map((c) => escapeHtml(c.id)).join("、") + "）"],
    ].map(([k, v]) => '<div class="meta-item"><span class="k">' + k + '</span><span class="v">' + v + "</span></div>").join("") +
      '<div class="meta-item" style="grid-column:1/-1"><span class="k">块清单（按原档顺序）</span><div class="chip-row">' + chips + "</div></div>";

    const pUrl = "/api/jobs/" + job.job_id + "/download/preview";
    const aUrl = "/api/jobs/" + job.job_id + "/download/archive";
    const pLink = $("previewLink");
    const aLink = $("archiveLink");
    pLink.href = pUrl;
    aLink.href = aUrl;
    pLink.setAttribute("download", job.preview.download_name);
    aLink.setAttribute("download", job.archive.download_name);
    $("previewName").textContent = job.preview.download_name;
    $("previewMeta").textContent = fmtBytes(job.preview.size) + " · 仅 fmt+data";
    $("previewSha").textContent = "SHA-256 " + job.preview.sha256;
    $("archiveName").textContent = job.archive.download_name;
    $("archiveMeta").textContent = fmtBytes(job.archive.size) + " · 不含采样数据";
    $("archiveSha").textContent = "SHA-256 " + job.archive.sha256;

    splitResult.hidden = false;
    splitResult.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  splitForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearStatus(splitStatus);
    splitResult.hidden = true;
    const file = wavInput.files && wavInput.files[0];
    if (!file) {
      showStatus(splitStatus, "error", errorHtml("NO_FILE", "请先选择要拆分的 WAV 录音文件。"));
      return;
    }
    setBusy(splitSubmit, true, "正在流式解析与生成（大文件请稍候）…");
    try {
      const fd = new FormData();
      fd.append("wav", file, file.name);
      const res = await fetch("/api/split", { method: "POST", body: fd });
      const data = await res.json().catch(() => null);
      if (!res.ok || !data || data.ok === false) {
        const err = (data && data.error) || { code: "BAD_RESPONSE", message: "服务返回了无法解析的响应。" };
        showStatus(splitStatus, "error", errorHtml(err.code, err.message,
          "当次拆分未生成任何成品，请按原因修正后重试。"));
      } else {
        renderSplitResult(data.job);
        showStatus(splitStatus, "success",
          "拆分成功：试听 WAV 与场记留档文件已生成，请分别点击卡片上的“下载”。");
      }
    } catch (err) {
      showStatus(splitStatus, "error", errorHtml("NETWORK", "无法连接服务器：" + err.message + "。请确认服务已启动。"));
    } finally {
      setBusy(splitSubmit, false);
    }
  });

  $("splitReset").addEventListener("click", () => {
    splitForm.reset();
    wavInput.dispatchEvent(new Event("change"));
    clearStatus(splitStatus);
    splitResult.hidden = true;
  });

  // ------------------------------------------------------------ 还原
  const restoreForm = $("restoreForm");
  const restoreStatus = $("restoreStatus");
  const restoreResult = $("restoreResult");
  const restoreSubmit = $("restoreSubmit");
  let restoreObjectUrl = null;

  restoreForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearStatus(restoreStatus);
    restoreResult.hidden = true;
    const pv = previewInput.files && previewInput.files[0];
    const ar = archiveInput.files && archiveInput.files[0];
    if (!pv || !ar) {
      showStatus(restoreStatus, "error", errorHtml("MISSING_FILES",
        "请同时选择“试听 WAV”和“场记留档 .rarc”两份文件。"));
      return;
    }
    setBusy(restoreSubmit, true, "正在校验配对并逐字节重组…");
    try {
      const fd = new FormData();
      fd.append("preview", pv, pv.name);
      fd.append("archive", ar, ar.name);
      const res = await fetch("/api/restore", { method: "POST", body: fd });
      const ctype = res.headers.get("content-type") || "";
      if (ctype.includes("application/json")) {
        const data = await res.json().catch(() => null);
        const err = (data && data.error) || { code: "BAD_RESPONSE", message: "服务返回了无法解析的错误响应。" };
        showStatus(restoreStatus, "error", errorHtml(err.code, err.message,
          "当次还原没有成品可下载。"));
        return;
      }
      if (!res.ok) {
        showStatus(restoreStatus, "error", errorHtml("HTTP_" + res.status, "还原请求失败（HTTP " + res.status + "）。"));
        return;
      }
      const blob = await res.blob();
      const sha = res.headers.get("X-Restore-Sha256") || "";
      const size = Number(res.headers.get("X-Restore-Size") || blob.size);
      const cd = res.headers.get("Content-Disposition") || "";
      const name = filenameFromDisposition(cd, "restored.wav");

      if (restoreObjectUrl) URL.revokeObjectURL(restoreObjectUrl);
      restoreObjectUrl = URL.createObjectURL(blob);
      const again = $("restoreDownloadAgain");
      again.href = restoreObjectUrl;
      again.setAttribute("download", name);

      $("restoreMeta").innerHTML = [
        ["还原文件名", escapeHtml(name)],
        ["还原大小", fmtBytes(size)],
        ["整档 SHA-256", sha ? '<code style="font-size:.78rem">' + escapeHtml(sha) + "</code>" : "—"],
      ].map(([k, v]) => '<div class="meta-item"><span class="k">' + k + '</span><span class="v">' + v + "</span></div>").join("");

      restoreResult.hidden = false;
      restoreResult.scrollIntoView({ behavior: "smooth", block: "nearest" });
      showStatus(restoreStatus, "success",
        "校验全部通过（魔数、块边界、留档摘要、采样摘要、整档 SHA-256），还原文件与原档逐字节相同。");

      // 触发浏览器下载；若被拦截，用户可点结果区按钮。
      const a = document.createElement("a");
      a.href = restoreObjectUrl;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (err) {
      showStatus(restoreStatus, "error", errorHtml("NETWORK", "还原请求失败：" + err.message + "。"));
    } finally {
      setBusy(restoreSubmit, false);
    }
  });

  $("restoreReset").addEventListener("click", () => {
    restoreForm.reset();
    previewInput.dispatchEvent(new Event("change"));
    archiveInput.dispatchEvent(new Event("change"));
    clearStatus(restoreStatus);
    restoreResult.hidden = true;
  });

  // ------------------------------------------------------------ 样例一键载入
  document.querySelectorAll("[data-load-sample]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const url = btn.dataset.loadSample;
      const targetId = btn.dataset.target;
      const switchTo = btn.dataset.switch;
      try {
        btn.disabled = true;
        btn.textContent = "载入中…";
        const resp = await fetch(url);
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const blob = await resp.blob();
        const name = decodeURIComponent(url.split("/").pop());
        const file = new File([blob], name, { type: blob.type || "audio/wav" });
        const dt = new DataTransfer();
        dt.items.add(file);
        const input = $(targetId);
        input.files = dt.files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
        if (switchTo) switchTab(switchTo);
      } catch (err) {
        alert("样例载入失败：" + err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = btn.textContent.replace("载入中…", "载入到拆分");
      }
    });
  });

  $("loadPairBtn").addEventListener("click", async () => {
    await loadPair([
      ["/samples/field-notes-ok.preview.wav", "previewInput"],
      ["/samples/field-notes-ok.archive.rarc", "archiveInput"],
    ], $("loadPairBtn"), "一键载入还原");
  });

  $("loadPairDataFirstBtn").addEventListener("click", async () => {
    await loadPair([
      ["/samples/field-notes-data-first.preview.wav", "previewInput"],
      ["/samples/field-notes-data-first.archive.rarc", "archiveInput"],
    ], $("loadPairDataFirstBtn"), "一键载入还原");
  });

  $("loadBadHeaderBtn").addEventListener("click", async () => {
    await loadPair([
      ["/samples/field-notes-data-first.preview.wav", "previewInput"],
      ["/samples/field-notes-bad-header.archive.rarc", "archiveInput"],
    ], $("loadBadHeaderBtn"), "载入失配演练");
  });

  async function loadPair(pairs, btn, idleText) {
    try {
      btn.disabled = true;
      btn.textContent = "载入中…";
      for (const [url, inputId] of pairs) {
        const resp = await fetch(url);
        if (!resp.ok) throw new Error(url + " HTTP " + resp.status);
        const blob = await resp.blob();
        const name = decodeURIComponent(url.split("/").pop());
        const file = new File([blob], name, { type: blob.type || "application/octet-stream" });
        const dt = new DataTransfer();
        dt.items.add(file);
        const input = $(inputId);
        input.files = dt.files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }
      switchTab("restore");
    } catch (err) {
      alert("样例对载入失败：" + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = idleText;
    }
  }
})();
