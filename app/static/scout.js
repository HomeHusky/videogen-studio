let scoutRuns = [];
const scoutStages = {
  MUSE: "Muse · Bản hình",
  RESEARCH: "Đang thu thập", PENDING_LLM: "Chờ AI biên tập", PLANNING: "Chia cảnh và tạo giọng",
  RENDERING: "Đang dựng", QA: "Kiểm tra hình và tiếng", DRIVE: "Đồng bộ Drive",
  FAILED: "Cần kiểm tra", READY: "Đã bàn giao"
};

function renderScout(data) {
  const report = document.getElementById("scout-report");
  if (!report) return;
  if (!data) {
    document.getElementById("scout-mode").textContent = "Không tải được trạng thái";
    return;
  }
  scoutRuns = data.runs;
  const {enabled, topic} = data.controls;
  document.getElementById("scout-mode").textContent = (enabled ? "08:00 · Máy cá nhân" : "Đã tạm dừng") +
    " · Tự đăng" + (topic ? " · " + topic : "");
  if (document.getElementById("scout-form").hidden) {
    document.getElementById("scout-enable").checked = enabled;
    document.getElementById("scout-topic").value = topic;
  }
  const sig = scoutRuns.map(r => r.updated_at + r.status + r.muse_status).join("|");
  if (report.dataset.sig === sig) return;
  report.dataset.sig = sig;
  report.innerHTML = scoutRuns.map((r,i) => {
    const cut = r.delivery;
    const body = `<div class="scout-bar">
      <b>${esc(cut?.title || r.ideas[0]?.topic || "Tập " + r.day)}</b>
      ${r.status ? pillHtml(r.status) : esc(scoutStages[r.stage])}
      ${cut ? `<a class="text-link" href="https://drive.google.com/file/d/${esc(cut.file_id)}/view" target="_blank" rel="noopener">Mở Drive ↗</a>
      <button class="btn btn-sm" onclick="copyScoutCaption('${r.job_id}')">Sao chép caption</button>` : ""}
      ${r.status === "PENDING_APPROVAL" ? `<button class="btn btn-primary btn-sm" onclick="reviewScout()">Duyệt video</button>` : ""}
      </div>
      ${r.muse_job ? `<div class="scout-bar"><strong>Muse · ${r.reused ? "Dựng lại từ cảnh có sẵn" : "Tạo cảnh mới"}</strong>
        ${cut ? "VieNeu → HyperFrames" : pillHtml(r.muse_status)}
        <span class="muted-sm">${esc(r.muse_job)}</span></div>` : ""}
      ${r.manual_filename ? `<div class="scout-bar">
        <span>Muse yêu cầu tạo video trong chat. Lưu file ${esc(r.manual_filename)} vào VideoGen_Pipeline.</span>
        <button class="btn btn-sm" onclick="copyMuseRequest(${i})">Sao chép prompt Muse</button>
        <button class="btn btn-primary btn-sm" onclick="receiveMuse(${i})">Nhận link MP4</button></div>` : ""}
      <div class="muted-sm">${esc(r.day.slice(0,10))} · ${r.stories} bài · ${r.guides} hướng dẫn
        ${cut ? " · " + esc(cut.voice) + " · " + cut.duration + " giây" : ""}
        · Cập nhật ${new Date(r.updated_at).toLocaleString("vi-VN")}</div>
      ${r.error ? `<p>${esc(r.error)}</p>` : ""}
      ${r.ideas.length ? `<details><summary>Ý tưởng và nguồn tham khảo</summary><div class="scout-grid">
        ${r.ideas.map((idea,k) => `<article><b>${k ? k+1 : "Đã chọn"} · ${esc(idea.topic)}</b>
          <p>${esc(idea.angle)}</p><p>${esc(idea.rationale)}</p>
          <a class="text-link" href="${esc(idea.sourceUrls[0])}" target="_blank" rel="noopener noreferrer">Nguồn ↗</a>
          <button class="btn btn-sm" onclick="useScoutIdea(${i},${k})">Ưu tiên lần sau</button></article>`).join("")}
      </div></details>` : ""}
      ${r.notes ? `<details><summary>Ghi chú biên tập và bài học</summary><div class="scout-copy">${esc(r.notes)}</div></details>` : ""}
      ${cut ? `<details><summary>Kịch bản và caption</summary><div class="scout-copy">${esc(cut.script)}<hr>${esc(cut.caption)}</div></details>` : ""}`;
    return i ? `<details><summary>${esc(r.day.slice(0,10))} · ${esc(cut?.title || scoutStages[r.stage])}</summary>${body}</details>` : body;
  }).join("") || "Chưa có báo cáo của máy dựng.";
}

async function copyMuseRequest(i) {
  const r = scoutRuns[i];
  const prompt = `Tạo ngay trong cuộc trò chuyện này bằng Muse Video, không dùng hook. Mỗi đoạn là một cảnh 10 giây. Ghép cắt thẳng đúng thứ tự, dọc 720×1280, 24 fps, H.264 và AAC, không chữ hay thoại. Lưu MP4 tên ${r.manual_filename} vào thư mục Drive VideoGen_Pipeline, gửi lại link. Không đăng mạng xã hội.\n\n${r.manual_prompt}`;
  try {
    await navigator.clipboard.writeText(prompt);
    toast("Đã sao chép prompt Muse");
  } catch { window.prompt("Sao chép prompt", prompt); }
}

async function receiveMuse(i) {
  const r = scoutRuns[i];
  const link = window.prompt("Link Drive của " + r.manual_filename);
  if (!link) return;
  const id = googleDriveUrl(link.trim()).match(/\/file\/d\/([\w-]+)/)?.[1];
  if (!id) return toast("Link Drive không hợp lệ");
  try {
    await api(`/api/scout/master/${r.muse_job}/${id}`, {method:"PUT"});
    toast("Đã nhận bản hình, đang kiểm tra video.");
    await refreshAll();
  } catch (e) { toast(e.message); }
}

function reviewScout() {
  state.reviewBatchId = "batch_scout";
  document.getElementById("review-batch-select").value = state.reviewBatchId;
  switchView("review");
  setReviewTypeFilter("ALL", document.querySelector("#review-type-filters .filter-pill"));
}

function useScoutIdea(i,k) {
  const idea = scoutRuns[i].ideas[k];
  document.getElementById("scout-form").hidden = false;
  const field = document.getElementById("scout-topic");
  field.value = (idea.topic + " — " + idea.angle + " " + idea.sourceUrls[0]).slice(0,350);
  field.focus();
}

async function saveScout(event) {
  event.preventDefault();
  const body = {enabled: document.getElementById("scout-enable").checked,
    topic: document.getElementById("scout-topic").value.trim()};
  try {
    await api("/api/scout/controls", {method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
    document.getElementById("scout-form").hidden = true;
    toast("Đã lưu cài đặt Scout");
    await refreshAll();
  } catch (e) { toast(e.message); }
}

async function copyScoutCaption(id) {
  try {
    const text = state.jobs.find(j => j.id === id)?.brief || scoutRuns.find(r => r.job_id === id)?.delivery?.caption;
    if (!text) throw Error();
    await navigator.clipboard.writeText(text);
    toast("Đã sao chép caption");
  } catch { toast("Hãy mở Kịch bản và caption để sao chép thủ công."); }
}
